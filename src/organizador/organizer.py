"""Planejamento, execução e reversão da organização de uma pasta."""

from __future__ import annotations

import errno
import json
import logging
import os
import shutil
import stat
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from organizador.config import FALLBACK_CATEGORY, IGNORED_SUFFIXES

HISTORY_FILE = ".organizador-historico.json"

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Move:
    source: Path
    destination: Path


def plan_moves(
    folder: Path,
    extension_map: dict[str, str],
    *,
    by_date: bool = False,
    min_age_seconds: float = 0,
) -> list[Move]:
    """Calcula para onde cada arquivo da pasta deve ir, sem mover nada.

    Apenas arquivos do primeiro nível são considerados; subpastas (incluindo as
    de categorias já criadas) ficam intactas. Arquivos modificados há menos de
    ``min_age_seconds`` são ignorados, pois ainda podem estar sendo gravados.
    """
    moves: list[Move] = []
    reserved: set[Path] = set()
    now = time.time()

    for path in sorted(folder.iterdir()):
        if not _should_organize(path):
            continue

        modified_at = path.stat().st_mtime
        if min_age_seconds > 0 and now - modified_at < min_age_seconds:
            continue

        target_dir = folder / extension_map.get(path.suffix.lower(), FALLBACK_CATEGORY)
        if by_date:
            target_dir /= f"{datetime.fromtimestamp(modified_at):%Y-%m}"

        destination = _unique_destination(target_dir / path.name, reserved)
        reserved.add(destination)
        moves.append(Move(path, destination))

    return moves


def apply_moves(folder: Path, moves: list[Move]) -> list[Move]:
    """Move os arquivos, registra no histórico para permitir desfazer e retorna o que foi movido.

    Um arquivo que não pode ser movido (aberto em outro programa, por exemplo) é pulado
    com um aviso, sem impedir que os outros sejam organizados.
    """
    done: list[Move] = []
    try:
        for move in moves:
            try:
                move.destination.parent.mkdir(parents=True, exist_ok=True)
                _move_file(move.source, move.destination)
            except OSError as error:
                logger.warning("Ignorado: não foi possível mover %s (%s).", move.source.name, error)
                continue
            done.append(move)
            logger.info("%s -> %s", move.source.name, move.destination.relative_to(folder))
    finally:
        # Mesmo que a execução seja interrompida no meio, o que já foi movido fica registrado.
        if done:
            try:
                _append_history(folder, done)
            except OSError as error:
                logger.error("Histórico não gravado, não será possível desfazer esta execução: %s", error)
    return done


def undo_last(folder: Path) -> list[Move]:
    """Desfaz a última organização registrada e retorna os arquivos restaurados."""
    history = _load_history(folder)
    if not history:
        return []

    last_run = history.pop()
    restored: list[Move] = []
    failed: list[dict] = []
    for item in reversed(last_run["moves"]):
        current = folder / item["destination"]
        original = folder / item["source"]

        if not current.exists():
            logger.warning("Ignorado: %s não existe mais.", item["destination"])
            continue
        if original.exists():
            logger.warning("Ignorado: já existe um arquivo em %s.", item["source"])
            continue

        try:
            _move_file(current, original)
        except OSError as error:
            logger.warning("Ignorado: não foi possível restaurar %s (%s).", item["destination"], error)
            failed.append(item)
            continue
        restored.append(Move(current, original))
        logger.info("%s -> %s", item["destination"], item["source"])
        _remove_empty_parents(current.parent, stop_at=folder)

    if failed:
        # Continua no histórico para um próximo "desfazer" tentar de novo.
        history.append({**last_run, "moves": failed[::-1]})
    _save_history(folder, history)
    return restored


def _move_file(source: Path, destination: Path) -> None:
    """Renomeia o arquivo e só copia se o destino estiver em outro disco.

    ``shutil.move`` copia sempre que renomear falha: com o arquivo aberto em outro programa no
    Windows, a cópia seria criada, o original não sairia do lugar e cada nova tentativa do modo
    monitoramento deixaria mais uma cópia.
    """
    try:
        os.rename(source, destination)
    except OSError as error:
        if error.errno != errno.EXDEV:
            raise
        shutil.move(source, destination)


def _should_organize(path: Path) -> bool:
    return (
        path.is_file()
        and not _is_hidden(path)
        and path.suffix.lower() not in IGNORED_SUFFIXES
    )


def _is_hidden(path: Path) -> bool:
    if path.name.startswith("."):
        return True
    # No Windows o que esconde o arquivo é um atributo, não o nome (ex.: desktop.ini, ~$planilha.xlsx).
    attributes = getattr(path.stat(), "st_file_attributes", 0)
    return bool(attributes & stat.FILE_ATTRIBUTE_HIDDEN)


def _unique_destination(candidate: Path, reserved: set[Path]) -> Path:
    """Evita sobrescrever arquivos: ``foto.jpg`` vira ``foto (1).jpg`` e assim por diante."""
    destination = candidate
    counter = 1
    while destination.exists() or destination in reserved:
        destination = candidate.with_name(f"{candidate.stem} ({counter}){candidate.suffix}")
        counter += 1
    return destination


def _remove_empty_parents(directory: Path, stop_at: Path) -> None:
    while directory != stop_at and directory.is_dir() and not any(directory.iterdir()):
        directory.rmdir()
        directory = directory.parent


def _history_path(folder: Path) -> Path:
    return folder / HISTORY_FILE


def _load_history(folder: Path) -> list[dict]:
    path = _history_path(folder)
    if not path.exists():
        return []
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        # Gravação interrompida (queda de energia): guarda o arquivo e recomeça o histórico.
        backup = path.with_suffix(".corrompido.json")
        os.replace(path, backup)
        logger.warning("Histórico ilegível: guardado em %s e recomeçado.", backup.name)
        return []


def _save_history(folder: Path, history: list[dict]) -> None:
    path = _history_path(folder)
    if history:
        # Grava ao lado e troca no fim, para uma interrupção não deixar o histórico pela metade.
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(history, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(temporary, path)
    else:
        path.unlink(missing_ok=True)


def _append_history(folder: Path, moves: list[Move]) -> None:
    history = _load_history(folder)
    history.append(
        {
            "executado_em": datetime.now().isoformat(timespec="seconds"),
            "moves": [
                {
                    "source": move.source.relative_to(folder).as_posix(),
                    "destination": move.destination.relative_to(folder).as_posix(),
                }
                for move in moves
            ],
        }
    )
    _save_history(folder, history)
