"""Folds stored telemetry events into the alert cycles' state (migration V13).

Events received before V13 (pilot history) were stored but never applied to
the display rules. This replays every stored alerta_exibido and
feedback_enviado, oldest first, through the same code the API uses. Safe to
run again: displays and feedback are keyed by exibicao_id and feedback_id, so
a replayed event changes nothing. Ends by re-checking every active cycle, so
closures the rules call for are recorded even for events already folded.

Usage:
    python scripts/reprocessar_telemetria.py            # apply
    python scripts/reprocessar_telemetria.py --dry-run  # report and roll back

Uses the DATABASE_URL environment variable, like the API.
"""

import argparse
import asyncio
import sys
from collections import Counter
from pathlib import Path

from pydantic import ValidationError
from sqlalchemy import text

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.db.session import SessionLocal  # noqa: E402
from app.schemas.telemetry import TelemetryEventIn, parse_rule_event  # noqa: E402
from app.services.cycle_events import CycleEventProcessor  # noqa: E402

BATCH = 500


async def main(dry_run: bool) -> None:
    processor = CycleEventProcessor()
    counts: Counter[str] = Counter()
    async with SessionLocal() as db:
        result = await db.execute(text("""
            SELECT payload FROM monitoramento.telemetria_evento
            WHERE evento IN ('alerta_exibido', 'feedback_enviado')
            ORDER BY created_on
        """))
        events = []
        for (payload,) in result:
            try:
                rule_event = parse_rule_event(TelemetryEventIn.model_validate(payload).evento, payload)
            except ValidationError:
                counts["invalidos"] += 1  # stored before the rule fields were required
                continue
            if rule_event is not None:
                events.append(rule_event)
        # Oldest first by the real instant (offsets differ, so not by the text).
        events.sort(key=lambda e: e.ocorrido_em)
        for start in range(0, len(events), BATCH):
            await processor.apply(db, events[start:start + BATCH])
            counts["aplicados"] += len(events[start:start + BATCH])
        # Replayed events already folded change nothing, so also re-check every
        # active cycle against the rules.
        active = await db.execute(text(
            "SELECT alerta_id FROM monitoramento.alert_cycle WHERE estado = 'ativo' ORDER BY alerta_id"
        ))
        for alerta_id in active.scalars().all():
            cycle = await processor.close_if_rule_says(db, alerta_id=alerta_id, at=None)
            if cycle.state.estado != "ativo":
                counts["ciclos_encerrados_agora"] += 1
        if dry_run:
            await db.rollback()
            print("DRY-RUN: nothing persisted.")
        else:
            await db.commit()
    print(dict(counts))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true")
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())  # type: ignore[attr-defined]
    asyncio.run(main(parser.parse_args().dry_run))
