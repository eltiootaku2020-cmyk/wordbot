import os
import tempfile
from pathlib import Path
import uuid
import json
import re

import pytest

_TEST_DB_DIR = tempfile.TemporaryDirectory(prefix="canon-test-")
os.environ["APP_PROVIDER"] = "mock"
os.environ["APP_DB_PATH"] = str(Path(_TEST_DB_DIR.name) / "initial.sqlite3")

from fastapi.testclient import TestClient

import canon_manager.main as main_module
from canon_manager.main import app, database, build_context, session_row, apply_narrator_result, relevance_terms
from canon_manager.models import NarratorResponse, EventProposal, EnvironmentObservationProposal, KnowledgeTransmissionProposal, KnowledgeCorrectionProposal, StateChangeProposal, InventoryOperation, MovementProposal, PowerUseProposal, ResourceOperation
from canon_manager.behavior_runtime import _entity_perception_context, _planner_perception_metadata, tick_behavior_runtime


@pytest.fixture(autouse=True)
def isolate_test_database():
    """Each API test gets a clean SQLite file; TemporaryDirectory removes all of them at exit."""
    database.path = Path(_TEST_DB_DIR.name) / f"test-{uuid.uuid4().hex}.sqlite3"
    database.initialize()
    yield


def test_seeded_chat_turn_is_saved_and_changes_are_validated():
    with TestClient(app) as client:
        seed = client.post("/api/demo/seed", json={})
        assert seed.status_code == 200
        world_id = seed.json()["world_id"]
        session_id = seed.json()["session_id"]

        entities = client.get(f"/api/worlds/{world_id}/entities").json()
        maelis = next(entity for entity in entities if entity["name"] == "Maelis Orven")

        response = client.post(
            f"/api/sessions/{session_id}/turns",
            json={"request_id": "request-test-maelis-001", "text": "Hola, linda", "recipient_id": maelis["id"], "provider": "mock"}
        )
        assert response.status_code == 200, response.text
        data = response.json()

        assert "Apenas te conozco" in data["narration"]
        assert len(data["events"]) >= 1
        assert any(change["field"] == "confidence" for change in data["state"]["pending_changes"])
        assert any(item["display_name"] == "pañuelo gastado" for item in data["state"]["inventory"])

        messages = client.get(f"/api/sessions/{session_id}/messages").json()
        assert len(messages) == 2
        assert [message["role"] for message in messages] == ["user", "assistant"]

        retry = client.post(
            f"/api/sessions/{session_id}/turns",
            json={"request_id": "request-test-maelis-001", "text": "Hola, linda", "recipient_id": maelis["id"], "provider": "mock"}
        )
        assert retry.status_code == 200
        assert retry.json()["replayed"] is True
        assert retry.json()["turn_id"] == data["turn_id"]

        messages_after_retry = client.get(f"/api/sessions/{session_id}/messages").json()
        assert len(messages_after_retry) == 2
        state = client.get(f"/api/sessions/{session_id}/state").json()
        assert state["state"]["time_label"].endswith("08:01")
        assert state["state"]["location"] == "Claro en el Bosque de las Bestias"


def test_backup_endpoint_creates_a_copy():
    with TestClient(app) as client:
        seed = client.post("/api/demo/seed", json={}).json()
        response = client.post(f"/api/sessions/{seed['session_id']}/backup", json={})
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["backup_created"] is True
        assert Path(data["path"]).exists()



def test_restore_preview_describes_selected_backup_without_mutating_session():
    with TestClient(app) as client:
        seed = client.post("/api/demo/seed", json={}).json()
        session_id = seed["session_id"]
        backup = client.post(f"/api/sessions/{session_id}/backup", json={})
        assert backup.status_code == 200, backup.text
        backup_name = backup.json()["backup_name"]

        before = client.get(f"/api/sessions/{session_id}/state").json()
        response = client.get(
            f"/api/sessions/{session_id}/restore-preview",
            params={"backup_name": backup_name},
        )
        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["restorable"] is True
        assert payload["session_id"] == session_id
        assert payload["preview"]["backup_name"] == backup_name
        assert payload["preview"]["day"] == before["state"]["day"]
        assert payload["preview"]["minute_of_day"] == before["state"]["minute_of_day"]
        assert payload["preview"]["current_location"] == before["state"]["location"]
        assert payload["preview"]["counts"]["messages"] == len(
            client.get(f"/api/sessions/{session_id}/messages").json()
        )
        assert payload["preview"]["counts"]["inventory_items"] >= 0
        after = client.get(f"/api/sessions/{session_id}/state").json()
        assert after == before

        invalid = client.get(
            f"/api/sessions/{session_id}/restore-preview",
            params={"backup_name": "../outside.sqlite3"},
        )
        assert invalid.status_code == 422


def test_backup_restore_preserves_npc_reasoning_map_discovery_and_travel_state():
    with TestClient(app) as client:
        seeded = client.post("/api/demo/seed", json={}).json()
        session_id = seeded["session_id"]
        world_id = seeded["world_id"]
        entities = _entity_ids_by_name(client, world_id)
        protagonist_id = next(
            value for name, value in entities.items()
            if name.lower() in {"protagonista", "protagonist"}
        )
        maelis_id = entities["Maelis Orven"]
        brina_id = entities["Brina Solcor"]

        left_source_id, right_source_id = uuid.uuid4().hex, uuid.uuid4().hex
        left_communication_id, right_communication_id = uuid.uuid4().hex, uuid.uuid4().hex
        left_transmission_id, right_transmission_id = uuid.uuid4().hex, uuid.uuid4().hex
        reasoning_id = uuid.uuid4().hex
        with database.transaction() as conn:
            for event_id, ref, description in [
                (left_source_id, "source-left", "La puerta estaba abierta."),
                (right_source_id, "source-right", "La puerta estaba cerrada."),
                (left_communication_id, "communication-left", "Protagonista informa a Brina."),
                (right_communication_id, "communication-right", "Maelis informa a Brina."),
            ]:
                conn.execute(
                    "INSERT INTO events(id,session_id,turn_id,external_ref,kind,entity_id,description,"
                    "witnesses_json,status) VALUES(?,?,?,?,?,?,?,?,?)",
                    (
                        event_id, session_id, "backup-reasoning-turn", ref, "knowledge",
                        protagonist_id, description, json.dumps([protagonist_id, brina_id, maelis_id]),
                        "recorded",
                    ),
                )
            for transmission_id, request_id, source_id, communication_id, sender_id, report in [
                (left_transmission_id, "backup-reasoning-left", left_source_id,
                 left_communication_id, protagonist_id, "La puerta estaba abierta."),
                (right_transmission_id, "backup-reasoning-right", right_source_id,
                 right_communication_id, maelis_id, "La puerta estaba cerrada."),
            ]:
                conn.execute(
                    "INSERT INTO session_knowledge_transmissions("
                    "id,session_id,request_id,source_event_id,communication_event_id,sender_entity_id,"
                    "recipient_entity_id,transmission_kind,version_text,location,transmitted_total_minutes"
                    ") VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        transmission_id, session_id, request_id, source_id, communication_id,
                        sender_id, brina_id, "testimony", report, "Claro del bosque", 480,
                    ),
                )
            conn.execute(
                "INSERT INTO session_knowledge_reasoning_assessments("
                "id,session_id,request_id,assessor_entity_id,left_transmission_id,right_transmission_id,"
                "left_source_root_id,right_source_root_id,source_independence,outcome,confidence,rationale,"
                "assessed_total_minutes) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    reasoning_id, session_id, "backup-reasoning-assessment", brina_id,
                    left_transmission_id, right_transmission_id, left_source_id, right_source_id,
                    "independent", "contradiction", 75,
                    "Dos informes independientes describen estados incompatibles.", 480,
                ),
            )
            conn.execute(
                "INSERT INTO session_map_states("
                "session_id,region_id,x_m,y_m,cell_size_m,coordinate_system,exploration_json,schema_version"
                ") VALUES(?,?,?,?,?,?,?,?)",
                (
                    session_id, "bosque", 125.0, 250.0, 100.0, "local_cartesian_m_v1",
                    json.dumps({"discovered_cells": ["0:0", "1:0", "1:1"]}), 1,
                ),
            )
            conn.execute(
                "INSERT INTO session_travel_states("
                "session_id,region_id,route_json,next_waypoint_index,destination_x_m,destination_y_m,"
                "destination_label,status,elapsed_seconds,clock_minutes_applied"
                ") VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    session_id, "bosque", json.dumps({"waypoints": [[0, 0], [100, 0], [200, 100]]}),
                    2, 200.0, 100.0, "Aldea", "paused", 75, 1,
                ),
            )
            conn.execute(
                "INSERT INTO session_travel_steps(session_id,request_id,result_json) VALUES(?,?,?)",
                (session_id, "backup-travel-step-001", json.dumps({"advanced": True, "index": 1})),
            )

        backup = client.post(f"/api/sessions/{session_id}/backup", json={})
        assert backup.status_code == 200, backup.text
        backup_name = backup.json()["backup_name"]
        preview = client.get(
            f"/api/sessions/{session_id}/restore-preview",
            params={"backup_name": backup_name},
        )
        assert preview.status_code == 200, preview.text
        counts = preview.json()["preview"]["counts"]
        assert counts["session_knowledge_reasoning_assessments"] == 1
        assert counts["session_map_states"] == 1
        assert counts["session_travel_states"] == 1
        assert counts["session_travel_steps"] == 1

        with database.transaction() as conn:
            conn.execute("DELETE FROM session_knowledge_reasoning_assessments WHERE session_id=?", (session_id,))
            conn.execute("DELETE FROM session_knowledge_transmissions WHERE session_id=?", (session_id,))
            conn.execute("DELETE FROM session_map_states WHERE session_id=?", (session_id,))
            conn.execute("DELETE FROM session_travel_steps WHERE session_id=?", (session_id,))
            conn.execute("DELETE FROM session_travel_states WHERE session_id=?", (session_id,))

        restored = client.post(
            f"/api/sessions/{session_id}/restore",
            json={"backup_name": backup_name, "confirmation": "RESTAURAR"},
        )
        assert restored.status_code == 200, restored.text
        with database.connection() as conn:
            reasoning = conn.execute(
                "SELECT * FROM session_knowledge_reasoning_assessments WHERE id=?", (reasoning_id,)
            ).fetchone()
            left_report = conn.execute(
                "SELECT version_text FROM session_knowledge_transmissions WHERE id=?", (left_transmission_id,)
            ).fetchone()
            map_state = conn.execute(
                "SELECT * FROM session_map_states WHERE session_id=? AND region_id='bosque'", (session_id,)
            ).fetchone()
            travel_state = conn.execute(
                "SELECT * FROM session_travel_states WHERE session_id=?", (session_id,)
            ).fetchone()
            travel_step = conn.execute(
                "SELECT * FROM session_travel_steps WHERE session_id=? AND request_id='backup-travel-step-001'",
                (session_id,),
            ).fetchone()

        assert reasoning is not None
        assert reasoning["outcome"] == "contradiction"
        assert reasoning["assessor_entity_id"] == brina_id
        assert left_report is not None and left_report["version_text"] == "La puerta estaba abierta."
        assert map_state is not None
        assert map_state["exploration_json"] == json.dumps({"discovered_cells": ["0:0", "1:0", "1:1"]})
        assert travel_state is not None and travel_state["status"] == "paused"
        assert travel_state["destination_label"] == "Aldea"
        assert travel_step is not None
        assert json.loads(travel_step["result_json"])["advanced"] is True


def test_world_export_contains_only_authored_world_data_and_excludes_local_settings():
    import io
    import zipfile

    with TestClient(app) as client:
        seed = client.post("/api/demo/seed", json={}).json()
        world_id = seed["world_id"]
        with database.transaction() as conn:
            conn.execute(
                "INSERT INTO lore_entries(id,world_id,external_uid,title,keywords_json,content,priority,canon_status) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (uuid.uuid4().hex, world_id, "export-lore", "Entrada exportable", '["puente"]',
                 "El puente cruza el río.", 10, "confirmed"),
            )
            conn.execute(
                "INSERT INTO world_map_regions(world_id,region_id,map_json,schema_version) VALUES(?,?,?,?)",
                (world_id, "bosque", '{"bounds":[0,100]}', 1),
            )
            conn.execute(
                "INSERT INTO app_settings(setting_key,value_json) VALUES(?,?) "
                "ON CONFLICT(setting_key) DO UPDATE SET value_json=excluded.value_json",
                ("export-test-secret-marker", '"NO_EXPORTAR"'),
            )

        response = client.get(f"/api/worlds/{world_id}/export")
        assert response.status_code == 200, response.text
        assert response.headers["content-type"].startswith("application/zip")
        assert "attachment;" in response.headers["content-disposition"]
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            names = set(archive.namelist())
            assert names == {"manifest.json", "world.json"}
            manifest = json.loads(archive.read("manifest.json"))
            world = json.loads(archive.read("world.json"))
        assert manifest["format"] == "wordbot-portable-export"
        assert manifest["format_version"] == 1
        assert manifest["scope"] == "world"
        assert manifest["world_id"] == world_id
        assert manifest["excluded"] == [
            ".env", "API keys", "app_settings", "sessions", "session runtime data"
        ]
        assert world["world"]["id"] == world_id
        assert any(entry["external_uid"] == "export-lore" for entry in world["lore_entries"])
        assert any(region["region_id"] == "bosque" for region in world["world_map_regions"])
        world_text = json.dumps(world, ensure_ascii=False)
        assert "export-test-secret-marker" not in world_text
        assert "NO_EXPORTAR" not in world_text


def test_session_export_contains_one_session_world_and_jsonl_logs_without_other_sessions_or_settings():
    import io
    import zipfile

    with TestClient(app) as client:
        seed = client.post("/api/demo/seed", json={}).json()
        session_id, world_id = seed["session_id"], seed["world_id"]
        other = client.post(
            "/api/worlds/start",
            json={
                "name": "Mundo ajeno " + uuid.uuid4().hex,
                "protagonist_name": "Otra persona",
                "session_name": "Partida ajena",
                "location": "Otra ubicación",
                "cast": [],
                "initial_inventory": [],
            },
        )
        assert other.status_code == 200, other.text
        other_session_id = other.json()["session_id"]
        with database.transaction() as conn:
            session = conn.execute("SELECT protagonist_entity_id FROM sessions WHERE id=?", (session_id,)).fetchone()
            protagonist_id = session["protagonist_entity_id"]
            message_id = uuid.uuid4().hex
            conn.execute(
                "INSERT INTO messages(id,session_id,turn_id,client_request_id,turn_index,role,"
                "recipient_entity_id,content,provider,generation_status,metadata_json) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    message_id, session_id, "export-turn", "export-request-" + uuid.uuid4().hex,
                    1, "assistant", "", "La puerta se abre.", "mock", "complete",
                    json.dumps({"visibility": "scene", "audience_ids": [protagonist_id]}),
                ),
            )
            event_id = uuid.uuid4().hex
            conn.execute(
                "INSERT INTO events(id,session_id,turn_id,external_ref,kind,entity_id,description,"
                "witnesses_json,status) VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    event_id, session_id, "export-turn", "export-event", "observation",
                    protagonist_id, "La puerta se abre.", json.dumps([protagonist_id]), "recorded",
                ),
            )
            conn.execute(
                "INSERT INTO app_settings(setting_key,value_json) VALUES(?,?) "
                "ON CONFLICT(setting_key) DO UPDATE SET value_json=excluded.value_json",
                ("session-export-secret-marker", '"NO_EXPORTAR"'),
            )

        response = client.get(f"/api/sessions/{session_id}/export")
        assert response.status_code == 200, response.text
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            names = set(archive.namelist())
            manifest = json.loads(archive.read("manifest.json"))
            world = json.loads(archive.read("world.json"))
            session = json.loads(archive.read("session.json"))
            exported_messages = [
                json.loads(line) for line in archive.read("logs/messages.jsonl").decode("utf-8").splitlines()
            ]
            exported_events = [
                json.loads(line) for line in archive.read("logs/events.jsonl").decode("utf-8").splitlines()
            ]

        assert names == {
            "manifest.json", "world.json", "session.json",
            "logs/messages.jsonl", "logs/events.jsonl", "logs/state_changes.jsonl",
        }
        assert manifest["scope"] == "session"
        assert manifest["session_id"] == session_id
        assert manifest["world_id"] == world_id
        assert manifest["excluded"] == [
            ".env", "API keys", "app_settings", "other worlds", "other sessions"
        ]
        assert session["session"]["id"] == session_id
        assert any(row["id"] == message_id for row in session["tables"]["messages"])
        assert any(row["id"] == event_id for row in session["tables"]["events"])
        assert len(exported_messages) == 1
        assert exported_messages[0]["id"] == message_id
        assert len(exported_events) == 1
        assert exported_events[0]["id"] == event_id
        assert world["world"]["id"] == world_id
        exported_text = json.dumps(
            {"manifest": manifest, "world": world, "session": session,
             "messages": exported_messages, "events": exported_events},
            ensure_ascii=False,
        )
        assert other_session_id not in exported_text
        assert "session-export-secret-marker" not in exported_text
        assert "NO_EXPORTAR" not in exported_text


def test_import_world_export_creates_isolated_copy_with_remapped_ids():
    import io
    import zipfile

    with TestClient(app) as client:
        seed = client.post("/api/demo/seed", json={}).json()
        original_world_id = seed["world_id"]
        with database.transaction() as conn:
            conn.execute(
                "INSERT INTO lore_entries(id,world_id,external_uid,title,keywords_json,content,priority,canon_status) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (uuid.uuid4().hex, original_world_id, "import-lore", "Lore de importación", '["torre"]',
                 "La torre está al norte.", 5, "confirmed"),
            )
        exported = client.get(f"/api/worlds/{original_world_id}/export")
        assert exported.status_code == 200, exported.text
        imported = client.post(
            "/api/import",
            content=exported.content,
            headers={"Content-Type": "application/zip"},
        )
        assert imported.status_code == 200, imported.text
        result = imported.json()
        imported_world_id = result["world_id"]
        assert imported_world_id != original_world_id
        assert result["scope"] == "world"
        assert result["world_name"].startswith("Isekai sin Destino") and result["world_name"].endswith("(importado)")
        with database.connection() as conn:
            original_entities = conn.execute(
                "SELECT id,name FROM entities WHERE world_id=? ORDER BY name", (original_world_id,)
            ).fetchall()
            imported_entities = conn.execute(
                "SELECT id,name FROM entities WHERE world_id=? ORDER BY name", (imported_world_id,)
            ).fetchall()
            imported_lore = conn.execute(
                "SELECT * FROM lore_entries WHERE world_id=? AND external_uid='import-lore'",
                (imported_world_id,),
            ).fetchone()
        assert [(row["name"]) for row in original_entities] == [row["name"] for row in imported_entities]
        assert {row["id"] for row in original_entities}.isdisjoint({row["id"] for row in imported_entities})
        assert imported_lore is not None
        assert imported_lore["content"] == "La torre está al norte."


def test_import_session_export_remaps_foreign_keys_and_restores_state_without_other_sessions():
    with TestClient(app) as client:
        seeded = client.post("/api/demo/seed", json={}).json()
        original_session_id = seeded["session_id"]
        original_world_id = seeded["world_id"]
        with database.transaction() as conn:
            session = conn.execute(
                "SELECT protagonist_entity_id FROM sessions WHERE id=?", (original_session_id,)
            ).fetchone()
            protagonist_id = session["protagonist_entity_id"]
            maelis_id = conn.execute(
                "SELECT id FROM entities WHERE world_id=? AND name='Maelis Orven'",
                (original_world_id,),
            ).fetchone()["id"]
            message_id = uuid.uuid4().hex
            turn_id = "portable-import-turn"
            conn.execute(
                "INSERT INTO messages(id,session_id,turn_id,client_request_id,turn_index,role,"
                "recipient_entity_id,content,provider,generation_status,metadata_json) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    message_id, original_session_id, turn_id, "portable-import-" + uuid.uuid4().hex,
                    1, "assistant", maelis_id, "Maelis ve la torre.", "mock", "complete",
                    json.dumps({"visibility": "scene", "audience_ids": [protagonist_id, maelis_id]}),
                ),
            )
            event_id = uuid.uuid4().hex
            conn.execute(
                "INSERT INTO events(id,session_id,turn_id,external_ref,kind,entity_id,description,"
                "witnesses_json,status,source_message_id) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    event_id, original_session_id, turn_id, "portable-import-event",
                    "observation", maelis_id, "Maelis observa la torre.",
                    json.dumps([protagonist_id, maelis_id]), "recorded", message_id,
                ),
            )
            conn.execute(
                "INSERT INTO session_map_states(session_id,region_id,x_m,y_m,cell_size_m,exploration_json) "
                "VALUES(?,?,?,?,?,?)",
                (
                    original_session_id, "bosque", 50.0, 75.0, 100.0,
                    json.dumps({"discovered_cells": ["0:0", "1:0"]}),
                ),
            )
            conn.execute(
                "INSERT INTO inventory_items(id,session_id,item_key,display_name,quantity,condition,carrier_entity_id,location) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (
                    uuid.uuid4().hex, original_session_id, "portable-sword", "Espada de prueba",
                    1, "normal", protagonist_id, "Claro del bosque",
                ),
            )

        exported = client.get(f"/api/sessions/{original_session_id}/export")
        assert exported.status_code == 200, exported.text
        imported = client.post(
            "/api/import",
            content=exported.content,
            headers={"Content-Type": "application/zip"},
        )
        assert imported.status_code == 200, imported.text
        result = imported.json()
        imported_session_id = result["session_id"]
        imported_world_id = result["world_id"]
        assert imported_session_id != original_session_id
        assert imported_world_id != original_world_id
        with database.connection() as conn:
            imported_session = conn.execute(
                "SELECT * FROM sessions WHERE id=?", (imported_session_id,)
            ).fetchone()
            imported_message = conn.execute(
                "SELECT * FROM messages WHERE session_id=?", (imported_session_id,)
            ).fetchone()
            imported_event = conn.execute(
                "SELECT * FROM events WHERE session_id=?", (imported_session_id,)
            ).fetchone()
            imported_map = conn.execute(
                "SELECT * FROM session_map_states WHERE session_id=?", (imported_session_id,)
            ).fetchone()
            imported_item = conn.execute(
                "SELECT * FROM inventory_items WHERE session_id=?", (imported_session_id,)
            ).fetchone()
            imported_entity_ids = {
                row["id"] for row in conn.execute(
                    "SELECT id FROM entities WHERE world_id=?", (imported_world_id,)
                ).fetchall()
            }
            foreign_key_errors = conn.execute("PRAGMA foreign_key_check").fetchall()

        assert imported_session is not None
        assert imported_session["world_id"] == imported_world_id
        assert imported_session["protagonist_entity_id"] in imported_entity_ids
        assert imported_message is not None
        assert imported_message["id"] != message_id
        assert imported_message["recipient_entity_id"] in imported_entity_ids
        assert imported_event is not None
        assert imported_event["id"] != event_id
        assert imported_event["source_message_id"] == imported_message["id"]
        imported_witnesses = json.loads(imported_event["witnesses_json"])
        assert imported_session["protagonist_entity_id"] in imported_witnesses
        assert imported_map is not None
        assert json.loads(imported_map["exploration_json"])["discovered_cells"] == ["0:0", "1:0"]
        assert imported_item is not None
        assert imported_item["carrier_entity_id"] == imported_session["protagonist_entity_id"]
        assert not foreign_key_errors


def test_portable_import_rejects_unknown_or_malformed_packages_without_mutating_database():
    with TestClient(app) as client:
        before = client.get("/api/worlds").json()
        response = client.post(
            "/api/import",
            content=b"not a zip",
            headers={"Content-Type": "application/zip"},
        )
        assert response.status_code == 422
        assert client.get("/api/worlds").json() == before


def test_restore_accepts_older_backup_without_new_session_tables():
    import sqlite3

    with TestClient(app) as client:
        seed = client.post("/api/demo/seed", json={}).json()
        session_id = seed["session_id"]
        backup = client.post(f"/api/sessions/{session_id}/backup", json={})
        assert backup.status_code == 200, backup.text
        backup_path = Path(backup.json()["path"])

        # Simulate a backup made before the map, travel and NPC reasoning tables existed.
        with sqlite3.connect(str(backup_path)) as backup_conn:
            backup_conn.execute("PRAGMA foreign_keys=OFF")
            for table in (
                "session_knowledge_reasoning_assessments",
                "session_travel_steps",
                "session_travel_states",
                "session_map_states",
            ):
                backup_conn.execute(f'DROP TABLE "{table}"')
            backup_conn.commit()

        restored = client.post(
            f"/api/sessions/{session_id}/restore",
            json={"backup_name": backup.json()["backup_name"], "confirmation": "RESTAURAR"},
        )
        assert restored.status_code == 200, restored.text
        with database.connection() as conn:
            for table in (
                "session_knowledge_reasoning_assessments",
                "session_travel_steps",
                "session_travel_states",
                "session_map_states",
            ):
                count = conn.execute(
                    f"SELECT COUNT(*) AS n FROM {table} WHERE session_id=?",
                    (session_id,),
                ).fetchone()["n"]
                assert count == 0


def test_session_usage_summary_aggregates_only_reported_tokens_and_separates_unknown_calls():
    with TestClient(app) as client:
        seed = client.post("/api/demo/seed", json={}).json()
        session_id = seed["session_id"]
        with database.transaction() as conn:
            rows = [
                ("openai", {
                    "provider_usage": {
                        "status": "reported", "provider": "openai", "model": "gpt-test",
                        "input_tokens": 120, "output_tokens": 45, "total_tokens": 165,
                    }
                }),
                ("gemini", {
                    "provider_usage": {
                        "status": "reported", "provider": "gemini", "model": "gemini-test",
                        "input_tokens": 80, "output_tokens": 20, "total_tokens": 100,
                    }
                }),
                ("chatgpt_web", {
                    "provider_usage": {
                        "status": "unavailable", "provider": "chatgpt_web",
                        "reason": "manual web mode",
                    }
                }),
                ("mock", {
                    "provider_usage": {
                        "status": "not_applicable", "provider": "mock",
                    }
                }),
                ("legacy", {}),
            ]
            for index, (provider_name, metadata) in enumerate(rows):
                conn.execute(
                    "INSERT INTO messages(id,session_id,turn_id,client_request_id,turn_index,role,"
                    "recipient_entity_id,content,provider,generation_status,metadata_json) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        uuid.uuid4().hex, session_id, f"usage-turn-{index}",
                        f"usage-request-{index}", index + 1, "assistant", "",
                        "Respuesta de prueba.", provider_name, "complete",
                        json.dumps(metadata),
                    ),
                )

        response = client.get(f"/api/sessions/{session_id}/usage")
        assert response.status_code == 200, response.text
        summary = response.json()
        assert summary["assistant_calls"] == 5
        assert summary["reported_calls"] == 2
        assert summary["unavailable_calls"] == 1
        assert summary["not_applicable_calls"] == 1
        assert summary["legacy_untracked_calls"] == 1
        assert summary["input_tokens"] == 200
        assert summary["output_tokens"] == 65
        assert summary["total_tokens"] == 265
        assert summary["by_provider"]["openai"]["total_tokens"] == 165
        assert summary["by_provider"]["gemini"]["total_tokens"] == 100
        assert "cost" not in summary
        assert client.get("/api/sessions/missing/usage").status_code == 404


def test_history_search_finds_messages_and_events_with_accent_insensitive_terms_only_in_selected_session():
    with TestClient(app) as client:
        seed = client.post("/api/demo/seed", json={}).json()
        session_id = seed["session_id"]
        other = client.post(
            "/api/worlds/start",
            json={
                "name": "Otra sesión para búsqueda " + uuid.uuid4().hex,
                "protagonist_name": "Otra persona",
                "session_name": "Sesión ajena",
                "location": "Otra ubicación",
                "cast": [],
                "initial_inventory": [],
            },
        )
        assert other.status_code == 200, other.text
        other_session_id = other.json()["session_id"]

        message_ids = []
        with database.transaction() as conn:
            for target_session, turn_id, role, content in [
                (session_id, "history-search-turn", "user", "Busco el medallón de obsidiana."),
                (session_id, "history-search-turn", "assistant", "El medallón de obsidiana quedó bajo la torre."),
                (other_session_id, "other-history-turn", "user", "El medallón de obsidiana está en otra partida."),
            ]:
                message_id = uuid.uuid4().hex
                message_ids.append(message_id)
                conn.execute(
                    "INSERT INTO messages(id,session_id,turn_id,client_request_id,turn_index,role,"
                    "recipient_entity_id,content,provider,generation_status,metadata_json) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        message_id, target_session, turn_id, "history-" + uuid.uuid4().hex,
                        5, role, "", content, "mock", "complete",
                        json.dumps({"visibility": "scene", "audience_ids": []}),
                    ),
                )
            event_id = uuid.uuid4().hex
            conn.execute(
                "INSERT INTO events(id,session_id,turn_id,external_ref,kind,entity_id,description,"
                "witnesses_json,status) VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    event_id, session_id, "history-search-turn", "history-medallion",
                    "clue", "", "El medallón de obsidiana fue visto bajo la torre del norte.",
                    "[]", "recorded",
                ),
            )

        first_page = client.get(
            f"/api/sessions/{session_id}/history-search",
            params={"q": "MEDALLON obsidiana", "limit": 2},
        )
        assert first_page.status_code == 200, first_page.text
        data = first_page.json()
        assert data["total"] == 3
        assert len(data["results"]) == 2
        assert data["next_offset"] == 2
        assert any(item["type"] == "message" for item in data["results"])

        second_page = client.get(
            f"/api/sessions/{session_id}/history-search",
            params={"q": "medallon obsidiana", "limit": 2, "offset": 2},
        )
        assert second_page.status_code == 200, second_page.text
        assert len(second_page.json()["results"]) == 1
        assert second_page.json()["results"][0]["type"] in {"message", "event"}

        isolated = client.get(
            f"/api/sessions/{other_session_id}/history-search",
            params={"q": "medallon obsidiana"},
        )
        assert isolated.status_code == 200, isolated.text
        assert isolated.json()["total"] == 1
        assert isolated.json()["results"][0]["id"] == message_ids[2]

        invalid = client.get(
            f"/api/sessions/{session_id}/history-search",
            params={"q": "!!"},
        )
        assert invalid.status_code == 422


def test_interrupted_turn_is_recovered_without_losing_user_message():
    with TestClient(app) as client:
        seed = client.post("/api/demo/seed", json={}).json()
        session_id = seed["session_id"]
        turn_id = "interrupted-" + uuid.uuid4().hex
        request_id = "interrupted-request-" + uuid.uuid4().hex[:16]
        with database.transaction() as conn:
            turn_index = conn.execute(
                "SELECT COALESCE(MAX(turn_index),0)+1 AS n FROM messages WHERE session_id=?",
                (session_id,)
            ).fetchone()["n"]
            conn.execute(
                "INSERT INTO messages(id,session_id,turn_id,client_request_id,turn_index,role,"
                "recipient_entity_id,content,provider,generation_status,metadata_json) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    uuid.uuid4().hex, session_id, turn_id, request_id, turn_index, "user", "",
                    "Sí, sigo por el sendero.", "mock", "processing",
                    json.dumps({"visibility": "scene", "audience_ids": []})
                )
            )

        assert main_module.recover_interrupted_turns() == 1
        messages = client.get(f"/api/sessions/{session_id}/messages").json()
        recovered = next(message for message in messages if message["turn_id"] == turn_id)
        assert recovered["generation_status"] == "failed"
        assert recovered["content"] == "Sí, sigo por el sendero."
        assert recovered["client_request_id"] == request_id
        metadata = json.loads(recovered["metadata_json"])
        assert metadata["recovered_after_restart"] is True
        assert "No se aplicaron cambios" in metadata["recovery_note"]
        assert main_module.recover_interrupted_turns() == 0



def test_startup_recovery_preserves_turn_owned_by_live_process(monkeypatch):
    with TestClient(app) as client:
        seed = client.post("/api/demo/seed", json={}).json()
        session_id = seed["session_id"]
        live_turn_id = "live-owner-" + uuid.uuid4().hex
        dead_turn_id = "dead-owner-" + uuid.uuid4().hex
        with database.transaction() as conn:
            next_index = int(conn.execute(
                "SELECT COALESCE(MAX(turn_index),0)+1 AS n FROM messages WHERE session_id=?",
                (session_id,)
            ).fetchone()["n"])
            for offset, (turn_id, owner_pid) in enumerate([
                (live_turn_id, 10101),
                (dead_turn_id, 20202),
            ]):
                conn.execute(
                    "INSERT INTO messages(id,session_id,turn_id,client_request_id,turn_index,role,"
                    "recipient_entity_id,content,provider,generation_status,metadata_json) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        uuid.uuid4().hex, session_id, turn_id,
                        "owner-recovery-" + uuid.uuid4().hex, next_index + offset, "user", "",
                        "Acción en curso", "mock", "processing",
                        json.dumps({
                            "visibility": "scene",
                            "audience_ids": [],
                            "processing_owner_pid": owner_pid,
                        })
                    )
                )

        # Also exercise the real liveness probe for the current OS before
        # replacing it with deterministic owners for the recovery regression.
        assert main_module._process_is_alive(os.getpid()) is True
        assert main_module._process_is_alive(2**31 - 1) is False

        # Model the OS process check deterministically: 10101 is alive, 20202 is gone.
        monkeypatch.setattr(
            main_module, "_process_is_alive", lambda pid, expected_start_token=None: pid == 10101
        )
        recovered = main_module.recover_interrupted_turns()
        assert recovered == 1

        with database.connection() as conn:
            live = conn.execute(
                "SELECT generation_status FROM messages WHERE session_id=? AND turn_id=?",
                (session_id, live_turn_id)
            ).fetchone()
            dead = conn.execute(
                "SELECT generation_status,metadata_json FROM messages WHERE session_id=? AND turn_id=?",
                (session_id, dead_turn_id)
            ).fetchone()
        assert live["generation_status"] == "processing"
        assert dead["generation_status"] == "failed"
        assert json.loads(dead["metadata_json"])["recovered_after_restart"] is True

def test_backup_for_one_session_is_not_blocked_by_another_session_turn():
    with TestClient(app) as client:
        first = client.post("/api/demo/seed", json={}).json()
        second_response = client.post(
            "/api/worlds/start",
            json={
                "name": "Otra partida para respaldo " + uuid.uuid4().hex,
                "protagonist_name": "Protagonista",
                "session_name": "Partida independiente",
                "location": "Otra ubicación",
                "cast": [],
                "initial_inventory": []
            }
        )
        assert second_response.status_code == 200, second_response.text
        second = second_response.json()
        assert first["session_id"] != second["session_id"]

        with database.transaction() as conn:
            conn.execute(
                "INSERT INTO messages(id,session_id,turn_id,client_request_id,turn_index,role,"
                "recipient_entity_id,content,provider,generation_status,metadata_json) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    uuid.uuid4().hex, second["session_id"], "other-session-processing",
                    "processing-request-" + uuid.uuid4().hex[:12], 999, "user", "",
                    "Un turno de otra partida sigue en curso.", "mock", "processing",
                    json.dumps({"visibility": "scene", "audience_ids": []})
                )
            )

        response = client.post(f"/api/sessions/{first['session_id']}/backup", json={})
        assert response.status_code == 200, response.text
        assert response.json()["backup_created"] is True


def test_pending_major_event_can_be_approved_or_rejected():
    with TestClient(app) as client:
        seed = client.post("/api/demo/seed", json={}).json()
        session_id = seed["session_id"]
        world_id = seed["world_id"]
        entities = client.get(f"/api/worlds/{world_id}/entities").json()
        maelis = next(entity for entity in entities if entity["name"] == "Maelis Orven")
        approved_id = uuid.uuid4().hex
        rejected_id = uuid.uuid4().hex
        change_id = uuid.uuid4().hex
        with database.transaction() as conn:
            conn.execute(
                "INSERT INTO events(id,session_id,turn_id,external_ref,kind,entity_id,description,witnesses_json,status) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (approved_id, session_id, "test-turn-a", "e-a", "major_change", maelis["id"],
                 "Evento de alto impacto de prueba", "[]", "pending")
            )
            conn.execute(
                "INSERT INTO events(id,session_id,turn_id,external_ref,kind,entity_id,description,witnesses_json,status) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (rejected_id, session_id, "test-turn-b", "e-b", "major_change", maelis["id"],
                 "Evento de prueba que se rechaza", "[]", "pending")
            )
            conn.execute(
                "INSERT INTO state_changes(id,session_id,turn_id,external_ref,entity_id,field,operation,"
                "proposed_value_json,status,reason,source_event_id) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (change_id, session_id, "test-turn-b", "c-b", maelis["id"], "confidence", "delta",
                 '{"numeric_value":-1}', "pending", "Cambio ligado al evento rechazable", rejected_id)
            )

        state = client.get(f"/api/sessions/{session_id}/state").json()
        assert any(event["id"] == approved_id for event in state["pending_events"])
        approve = client.post(f"/api/sessions/{session_id}/events/{approved_id}/approve", json={})
        assert approve.status_code == 200, approve.text
        reject = client.post(f"/api/sessions/{session_id}/events/{rejected_id}/reject", json={})
        assert reject.status_code == 200, reject.text

        with database.connection() as conn:
            approved = conn.execute("SELECT status FROM events WHERE id=?", (approved_id,)).fetchone()
            rejected = conn.execute("SELECT status FROM events WHERE id=?", (rejected_id,)).fetchone()
            linked_change = conn.execute("SELECT status FROM state_changes WHERE id=?", (change_id,)).fetchone()
        assert approved["status"] == "recorded"
        assert rejected["status"] == "rejected"
        assert linked_change["status"] == "rejected"



def test_create_world_and_start_with_cast_and_inventory():
    with TestClient(app) as client:
        response = client.post(
            "/api/worlds/start",
            json={
                "name": "Prueba mundo personalizado",
                "canon_text": "El canon breve se conserva localmente.",
                "protagonist_name": "Ari",
                "protagonist_profile": "El usuario controla al protagonista.",
                "session_name": "Primera partida",
                "location": "Puerto de prueba",
                "day": 1,
                "minute_of_day": 480,
                "cast": [
                    {"name": "Maelis Test", "kind": "character", "profile": "Maga curiosa."},
                    {"name": "Guardia Test", "kind": "npc", "profile": "Guarda la puerta."}
                ],
                "initial_inventory": [
                    {"name": "Pañuelo", "quantity": 1, "condition": "gastado"},
                    {"name": "Moneda", "quantity": 3, "condition": "normal"}
                ]
            }
        )
        assert response.status_code == 200, response.text
        data = response.json()
        world_id, session_id = data["world_id"], data["session_id"]

        entities = client.get(f"/api/worlds/{world_id}/entities").json()
        names = {entity["name"] for entity in entities}
        assert {"Ari", "Maelis Test", "Guardia Test"} <= names

        state = client.get(f"/api/sessions/{session_id}/state").json()
        assert state["state"]["location"] == "Puerto de prueba"
        assert state["state"]["time_label"].endswith("08:00")
        assert {person["name"] for person in state["participants"]} >= {"Ari", "Maelis Test", "Guardia Test"}
        items = {item["display_name"]: item for item in state["inventory"]}
        assert items["Pañuelo"]["quantity"] == 1
        assert items["Pañuelo"]["condition"] == "gastado"
        assert items["Moneda"]["quantity"] == 3


def test_world_creation_rolls_back_when_cast_has_duplicate_names():
    with TestClient(app) as client:
        before = {world["name"] for world in client.get("/api/worlds").json()}
        response = client.post(
            "/api/worlds/start",
            json={
                "name": "Prueba mundo con error",
                "canon_text": "",
                "protagonist_name": "Ari",
                "session_name": "Partida inválida",
                "location": "Bosque",
                "cast": [
                    {"name": "Mismo PNJ", "kind": "npc", "profile": ""},
                    {"name": "Mismo PNJ", "kind": "npc", "profile": ""}
                ],
                "initial_inventory": []
            }
        )
        assert response.status_code == 409
        after = {world["name"] for world in client.get("/api/worlds").json()}
        assert after == before


def test_load_actual_isekai_preset_imports_lorebook_and_starts_fresh_session():
    with TestClient(app) as client:
        first = client.post("/api/presets/isekai-sin-destino", json={})
        assert first.status_code == 200, first.text
        first_data = first.json()
        assert first_data["lore_entries"] == 77
        assert first_data["participants"] == 6
        assert first_data["inventory_items"] == 5

        state = client.get(f"/api/sessions/{first_data['session_id']}/state").json()
        assert state["state"]["location"] == "Claro del Bosque de las Bestias"
        assert state["state"]["time_label"].endswith("08:00")
        assert {person["name"] for person in state["participants"]} >= {
            "Protagonista", "Brina Solcor", "Ivar Dalen", "Maelis Orven", "Sera Linde", "Timo Venn"
        }
        item_names = {item["display_name"] for item in state["inventory"]}
        assert {"Camisa corriente", "Pantalones largos", "Pañuelo gastado", "Bolsita de tela vacía", "Cordel de cáñamo corto"} <= item_names
        assert any(resource["resource_key"] == "monedas" and resource["quantity"] == 0
                   for resource in state["resources"])

        second = client.post("/api/presets/isekai-sin-destino", json={})
        assert second.status_code == 200, second.text
        second_data = second.json()
        assert second_data["world_id"] == first_data["world_id"]
        assert second_data["session_id"] != first_data["session_id"]



def test_isekai_lorebook_import_quality_is_conservative_and_has_unique_keywords():
    lore_path = Path(__file__).resolve().parents[3] / "proyectos" / "isekai-sin-destino" / "LOREBOOK_IMPORT.json"
    payload = json.loads(lore_path.read_text(encoding="utf-8"))
    entries = list(payload["entries"].values())
    version_match = re.search(r"\bv(\d+\.\d+)\b", str(payload.get("description", "")))
    assert version_match, "La descripción del Lorebook debe declarar una versión."
    html_path = Path(__file__).resolve().parents[1] / "src" / "canon_manager" / "static" / "index.html"
    html = html_path.read_text(encoding="utf-8")
    button_match = re.search(
        r'<button id="isekaiPreset">Cargar Isekai sin Destino v(\d+\.\d+)</button>',
        html
    )
    assert button_match, "El botón del preset debe mostrar su versión."
    assert button_match.group(1) == version_match.group(1), (
        "La versión visible del preset debe coincidir con la del JSON: "
        f"interfaz={button_match.group(1)}, JSON={version_match.group(1)}"
    )

    assert len(entries) == 77
    seen_keywords = {}
    for entry in entries:
        content = str(entry.get("content", "")).strip()
        assert content, f"Entrada vacía: {entry.get('uid')}"
        assert len(content) < 1000, f"Content demasiado largo: uid={entry.get('uid')} length={len(content)}"
        for keyword in entry.get("key", []):
            normalized = str(keyword).strip().casefold()
            assert normalized, f"Palabra clave vacía: uid={entry.get('uid')}"
            assert normalized not in seen_keywords, (
                f"Palabra clave duplicada {normalized!r}: UID {seen_keywords.get(normalized)} y {entry.get('uid')}"
            )
            seen_keywords[normalized] = entry.get("uid")


def test_private_turn_is_not_visible_to_other_npcs():
    with TestClient(app) as client:
        started = client.post(
            "/api/worlds/start",
            json={
                "name": "Prueba de privacidad " + uuid.uuid4().hex,
                "canon_text": "El contexto privado solo lo conocen el protagonista y su destinataria.",
                "protagonist_name": "Protagonista",
                "session_name": "Prueba privada",
                "location": "Claro del bosque",
                "cast": [
                    {"name": "Maelis Orven", "kind": "character", "profile": "Maga curiosa."},
                    {"name": "Ivar Dalen", "kind": "character", "profile": "Lancero sarcástico."},
                    {"name": "Brina Solcor", "kind": "character", "profile": "Guerrera prudente."}
                ],
                "initial_inventory": []
            }
        )
        assert started.status_code == 200, started.text
        world_id, session_id = started.json()["world_id"], started.json()["session_id"]
        entities = client.get(f"/api/worlds/{world_id}/entities").json()
        by_name = {entity["name"]: entity for entity in entities}
        maelis = by_name["Maelis Orven"]
        ivar = by_name["Ivar Dalen"]

        private_reply = client.post(
            f"/api/sessions/{session_id}/turns",
            json={
                "request_id": "private-maelis-0001",
                "text": "Hola, linda; esto es confidencial",
                "recipient_id": maelis["id"],
                "provider": "mock",
                "visibility": "private"
            }
        )
        assert private_reply.status_code == 200, private_reply.text
        narration = private_reply.json()["narration"]
        assert "Maelis" in narration
        assert "Ivar" not in narration
        assert "Brina" not in narration

        # The stored event must not list bystanders as witnesses.
        with database.connection() as conn:
            private_event = conn.execute(
                "SELECT witnesses_json,status FROM events WHERE session_id=? AND turn_id=?",
                (session_id, private_reply.json()["turn_id"])
            ).fetchone()
            assert private_event is not None
            assert ivar["id"] not in json.loads(private_event["witnesses_json"])
            assert private_event["status"] == "recorded"

            session = session_row(conn, session_id)
            context_for_ivar = build_context(
                conn, session, "¿Qué dijo Maelis?", ivar["id"],
                "future-turn-not-yet-created", visibility="scene"
            )
            private_context_for_ivar = build_context(
                conn, session, "Hola", ivar["id"],
                "future-private-turn", visibility="private",
                audience_ids=[session["protagonist_entity_id"], ivar["id"]]
            )

        # A private exchange and its events are omitted from Ivar's context,
        # even though Maelis remains physically present in the wider scene.
        assert not any("esto es confidencial" in msg["content"] for msg in context_for_ivar["recent_messages"])
        assert not any("incomodidad ante un saludo" in event["description"] for event in context_for_ivar["recent_events"])
        # Explicitly private scenes include only the protagonist and recipient.
        private_participant_ids = {person["id"] for person in private_context_for_ivar["participants"]}
        assert maelis["id"] not in private_participant_ids
        assert ivar["id"] in private_participant_ids


def test_private_turn_requires_recipient():
    with TestClient(app) as client:
        seed = client.post("/api/demo/seed", json={}).json()
        response = client.post(
            f"/api/sessions/{seed['session_id']}/turns",
            json={
                "request_id": "private-no-recipient",
                "text": "Hola",
                "provider": "mock",
                "visibility": "private"
            }
        )
        assert response.status_code == 422


def _create_state_ops_world(client):
    started = client.post(
        "/api/worlds/start",
        json={
            "name": "Prueba operaciones " + uuid.uuid4().hex,
            "canon_text": "Los cambios locales solo se aplican si tienen evento fuente válido.",
            "protagonist_name": "Protagonista",
            "session_name": "Prueba de operaciones",
            "location": "Claro del bosque",
            "cast": [
                {"name": "Maelis Orven", "kind": "character", "profile": "Maga curiosa."},
                {"name": "Ivar Dalen", "kind": "character", "profile": "Lancero sarcástico."},
                {"name": "Brina Solcor", "kind": "character", "profile": "Guerrera prudente."}
            ],
            "initial_inventory": [
                {"name": "Manzana", "quantity": 2, "condition": "normal"},
                {"name": "Cuerda", "quantity": 1, "condition": "normal"},
                {"name": "Cantimplora", "quantity": 1, "condition": "normal"},
                {"name": "Camisa", "quantity": 1, "condition": "normal"}
            ],
            "initial_resources": [
                {"key": "monedas", "name": "Monedas", "quantity": 5, "unit": "monedas"}
            ]
        }
    )
    assert started.status_code == 200, started.text
    data = started.json()
    entities = client.get(f"/api/worlds/{data['world_id']}/entities").json()
    return data, {entity["name"]: entity for entity in entities}


def _apply_synthetic_result(session_id, user_text, result):
    turn_id = uuid.uuid4().hex
    with database.transaction() as conn:
        session = session_row(conn, session_id)
        audience_ids = [
            row["entity_id"] for row in conn.execute(
                "SELECT entity_id FROM session_presence WHERE session_id=? AND presence_status='present'",
                (session_id,)
            ).fetchall()
        ]
        applied, pending = apply_narrator_result(
            conn, session, turn_id, "test-source-message", user_text, result, None,
            visibility="scene", audience_ids=audience_ids
        )
    return turn_id, applied, pending


def test_low_risk_inventory_consumption_is_applied_automatically():
    with TestClient(app) as client:
        started, entities = _create_state_ops_world(client)
        protagonist_id = entities["Protagonista"]["id"]
        witnesses = list(entities[name]["id"] for name in ("Protagonista", "Maelis Orven", "Ivar Dalen", "Brina Solcor"))
        result = NarratorResponse(
            narration="El protagonista come una manzana de sus provisiones.",
            events=[
                EventProposal(
                    ref="event-consume-apple",
                    kind="object",
                    entity_id=protagonist_id,
                    description="El protagonista consume una manzana de sus provisiones.",
                    witness_ids=witnesses
                )
            ],
            inventory_ops=[
                InventoryOperation(
                    operation="consume",
                    item_name="Manzana",
                    quantity=1,
                    carrier_entity_id=protagonist_id,
                    location="Claro del bosque",
                    reason="La manzana se consume en la escena.",
                    event_ref="event-consume-apple"
                )
            ]
        )
        turn_id, applied, pending = _apply_synthetic_result(started["session_id"], "Como una manzana", result)
        with database.connection() as conn:
            item = conn.execute(
                "SELECT quantity FROM inventory_items WHERE session_id=? AND item_key='manzana'",
                (started["session_id"],)
            ).fetchone()
            change = conn.execute(
                "SELECT status,old_value_json,accepted_value_json FROM state_changes WHERE session_id=? AND turn_id=? AND field='inventory'",
                (started["session_id"], turn_id)
            ).fetchone()
        assert item["quantity"] == 1
        assert change["status"] == "accepted"
        assert json.loads(change["accepted_value_json"])["quantity_after"] == 1
        assert any("Consumido: Manzana" in note for note in applied)
        assert not any("Inventario:" in note for note in pending)


def test_free_found_object_is_added_but_purchase_without_cost_stays_pending():
    with TestClient(app) as client:
        started, entities = _create_state_ops_world(client)
        protagonist_id = entities["Protagonista"]["id"]
        witnesses = list(entities[name]["id"] for name in ("Protagonista", "Maelis Orven", "Ivar Dalen", "Brina Solcor"))

        free_result = NarratorResponse(
            narration="Encuentras una manzana caída junto al sendero y la recoges.",
            events=[
                EventProposal(
                    ref="event-find-apple",
                    kind="object",
                    entity_id=protagonist_id,
                    description="El protagonista encuentra una manzana caída y la recoge del suelo.",
                    witness_ids=witnesses
                )
            ],
            inventory_ops=[
                InventoryOperation(
                    operation="acquire",
                    item_name="Manzana",
                    quantity=1,
                    carrier_entity_id=protagonist_id,
                    location="Claro del bosque",
                    reason="Hallazgo gratuito confirmado.",
                    event_ref="event-find-apple"
                )
            ]
        )
        free_turn, applied, pending = _apply_synthetic_result(
            started["session_id"], "Recojo la manzana que encontré", free_result
        )
        with database.connection() as conn:
            item = conn.execute(
                "SELECT quantity FROM inventory_items WHERE session_id=? AND item_key='manzana'",
                (started["session_id"],)
            ).fetchone()
        assert item["quantity"] == 3
        assert any("Hallazgo/regalo confirmado" in note for note in applied)
        assert not any("Inventario:" in note for note in pending)

        paid_result = NarratorResponse(
            narration="Pagas dos monedas y recibes otra manzana.",
            events=[
                EventProposal(
                    ref="event-buy-apple",
                    kind="object",
                    entity_id=protagonist_id,
                    description="El comerciante entrega una manzana tras el pago de dos monedas.",
                    witness_ids=witnesses
                )
            ],
            inventory_ops=[
                InventoryOperation(
                    operation="acquire",
                    item_name="Manzana",
                    quantity=1,
                    carrier_entity_id=protagonist_id,
                    location="Claro del bosque",
                    reason="Compra en el mercado.",
                    event_ref="event-buy-apple"
                )
            ]
        )
        paid_turn, paid_applied, paid_pending = _apply_synthetic_result(
            started["session_id"], "Compro una manzana por dos monedas", paid_result
        )
        with database.connection() as conn:
            item = conn.execute(
                "SELECT quantity FROM inventory_items WHERE session_id=? AND item_key='manzana'",
                (started["session_id"],)
            ).fetchone()
            change = conn.execute(
                "SELECT status,reason FROM state_changes WHERE session_id=? AND turn_id=? AND field='inventory'",
                (started["session_id"], paid_turn)
            ).fetchone()
        assert item["quantity"] == 3
        assert change["status"] == "pending"
        assert "coste total positivo" in change["reason"]
        assert any("Inventario:" in note for note in paid_pending)


def test_valid_npc_movement_is_applied_but_protagonist_movement_is_pending():
    with TestClient(app) as client:
        started, entities = _create_state_ops_world(client)
        protagonist_id = entities["Protagonista"]["id"]
        ivar_id = entities["Ivar Dalen"]["id"]
        witnesses = [protagonist_id, ivar_id]
        result = NarratorResponse(
            narration="Ivar deja el claro y se marcha hacia Brumaclara.",
            events=[
                EventProposal(
                    ref="event-ivar-leaves",
                    kind="location",
                    entity_id=ivar_id,
                    description="Ivar deja el claro y se marcha hacia Brumaclara.",
                    witness_ids=witnesses
                ),
                EventProposal(
                    ref="event-protagonist-move",
                    kind="location",
                    entity_id=protagonist_id,
                    description="El protagonista aparece en Valdoria sin una acción que lo justifique.",
                    witness_ids=witnesses
                )
            ],
            movements=[
                MovementProposal(
                    entity_id=ivar_id,
                    destination="Brumaclara",
                    reason="Ivar decide regresar a la aldea por el sendero.",
                    event_ref="event-ivar-leaves"
                ),
                MovementProposal(
                    entity_id=protagonist_id,
                    destination="Valdoria",
                    reason="Movimiento propuesto sin orden del usuario.",
                    event_ref="event-protagonist-move"
                )
            ]
        )
        turn_id, applied, pending = _apply_synthetic_result(
            started["session_id"], "Pregunto a Ivar qué hará", result
        )
        with database.connection() as conn:
            ivar_presence = conn.execute(
                "SELECT location,presence_status FROM session_presence WHERE session_id=? AND entity_id=?",
                (started["session_id"], ivar_id)
            ).fetchone()
            session = session_row(conn, started["session_id"])
            protagonist_change = conn.execute(
                "SELECT status,reason FROM state_changes WHERE session_id=? AND turn_id=? AND entity_id=? AND field='movement'",
                (started["session_id"], turn_id, protagonist_id)
            ).fetchone()
        assert ivar_presence["location"] == "Brumaclara"
        assert ivar_presence["presence_status"] == "away"
        assert session["current_location"] == "Claro del bosque"
        assert protagonist_change["status"] == "pending"
        assert "nunca mueve al protagonista" in protagonist_change["reason"]
        assert any("Movimiento de PNJ guardado" in note for note in applied)
        assert any("Movimiento de" in note for note in pending)

        # A character who moved to another location cannot remain selectable
        # as a direct conversation partner in the old scene.
        response = client.post(
            f"/api/sessions/{started['session_id']}/turns",
            json={
                "request_id": "talk-to-away-npc-001",
                "text": "Le pregunto a Ivar qué piensa",
                "recipient_id": ivar_id,
                "provider": "mock"
            }
        )
        assert response.status_code == 422
        assert "no está en la ubicación actual" in response.json()["detail"]



def test_conflicting_npc_destinations_in_one_turn_are_all_pending():
    with TestClient(app) as client:
        started, entities = _create_state_ops_world(client)
        session_id = started["session_id"]
        protagonist_id = entities["Protagonista"]["id"]
        ivar_id = entities["Ivar Dalen"]["id"]
        witnesses = [protagonist_id, ivar_id]
        initial_state = client.get(f"/api/sessions/{session_id}/state").json()
        initial_ivar = next(
            participant for participant in initial_state["participants"]
            if participant["id"] == ivar_id
        )
        initial_location = initial_ivar["location"]

        result = NarratorResponse(
            narration=(
                "Ivar parece marcharse hacia Brumaclara, pero la misma respuesta "
                "también afirma que se dirige al Puerto Gris."
            ),
            events=[
                EventProposal(
                    ref="ivar-leaves-to-bruma",
                    kind="location",
                    entity_id=ivar_id,
                    description="Ivar deja el claro y se marcha hacia Brumaclara.",
                    witness_ids=witnesses
                ),
                EventProposal(
                    ref="ivar-leaves-to-port",
                    kind="location",
                    entity_id=ivar_id,
                    description="Ivar deja el claro y se marcha hacia el Puerto Gris.",
                    witness_ids=witnesses
                )
            ],
            movements=[
                MovementProposal(
                    entity_id=ivar_id,
                    destination="Brumaclara",
                    reason="Ivar sale del claro hacia Brumaclara.",
                    event_ref="ivar-leaves-to-bruma"
                ),
                MovementProposal(
                    entity_id=ivar_id,
                    destination="Puerto Gris",
                    reason="Ivar sale del claro hacia el Puerto Gris.",
                    event_ref="ivar-leaves-to-port"
                )
            ]
        )
        turn_id, applied, pending = _apply_synthetic_result(
            session_id,
            "Le pregunto a Ivar si se queda o se marcha",
            result
        )

        with database.connection() as conn:
            presence = conn.execute(
                "SELECT location,presence_status FROM session_presence "
                "WHERE session_id=? AND entity_id=?",
                (session_id, ivar_id)
            ).fetchone()
            movement_changes = conn.execute(
                "SELECT status,reason,proposed_value_json FROM state_changes "
                "WHERE session_id=? AND turn_id=? AND field='movement' ORDER BY created_at,id",
                (session_id, turn_id)
            ).fetchall()

        assert presence["location"] == initial_location
        assert presence["presence_status"] == "present"
        assert len(movement_changes) == 2
        assert all(change["status"] == "pending" for change in movement_changes)
        assert all("varios movimientos" in change["reason"] for change in movement_changes)
        assert not any("Movimiento de PNJ guardado" in note for note in applied)
        assert sum("varios movimientos" in note for note in pending) == 2


def test_offscreen_npc_cannot_be_teleported_by_narrator_proposal():
    with TestClient(app) as client:
        started, entities = _create_state_ops_world(client)
        session_id = started["session_id"]
        protagonist_id = entities["Protagonista"]["id"]
        ivar_id = entities["Ivar Dalen"]["id"]
        present_witnesses = [protagonist_id, ivar_id]

        leave_result = NarratorResponse(
            narration="Ivar se despide y se marcha hacia Brumaclara.",
            events=[
                EventProposal(
                    ref="ivar-leaves-scene",
                    kind="location",
                    entity_id=ivar_id,
                    description="Ivar deja el claro y se marcha hacia Brumaclara.",
                    witness_ids=present_witnesses
                )
            ],
            movements=[
                MovementProposal(
                    entity_id=ivar_id,
                    destination="Brumaclara",
                    reason="Ivar se marcha por el sendero.",
                    event_ref="ivar-leaves-scene"
                )
            ]
        )
        _, applied_leave, pending_leave = _apply_synthetic_result(
            session_id, "Ivar se marcha hacia Brumaclara", leave_result
        )
        assert any("Movimiento de PNJ guardado" in note for note in applied_leave)
        assert not any("Movimiento de Ivar" in note for note in pending_leave)

        return_result = NarratorResponse(
            narration="La respuesta afirma que Ivar, aunque sigue fuera de escena, regresa instantáneamente al claro.",
            events=[
                EventProposal(
                    ref="ivar-teleport-back",
                    kind="location",
                    entity_id=ivar_id,
                    description="Ivar vuelve al claro sin que se describa su regreso.",
                    witness_ids=[protagonist_id]
                )
            ],
            movements=[
                MovementProposal(
                    entity_id=ivar_id,
                    destination="Claro del bosque",
                    reason="El narrador propone devolver a Ivar al lugar del protagonista sin una escena de regreso.",
                    event_ref="ivar-teleport-back"
                )
            ]
        )
        turn_id, applied_return, pending_return = _apply_synthetic_result(
            session_id, "Me quedo en el claro y espero", return_result
        )

        with database.connection() as conn:
            presence = conn.execute(
                "SELECT location,presence_status FROM session_presence "
                "WHERE session_id=? AND entity_id=?",
                (session_id, ivar_id)
            ).fetchone()
            movement = conn.execute(
                "SELECT status,reason FROM state_changes "
                "WHERE session_id=? AND turn_id=? AND field='movement' AND entity_id=?",
                (session_id, turn_id, ivar_id)
            ).fetchone()

        assert presence["location"] == "Brumaclara"
        assert presence["presence_status"] == "away"
        assert movement["status"] == "pending"
        assert "fuera de escena" in movement["reason"]
        assert not any("Movimiento de PNJ guardado" in note for note in applied_return)
        assert any("fuera de escena" in note for note in pending_return)


def test_routine_drop_transfer_and_condition_are_applied_with_source_events():
    with TestClient(app) as client:
        started, entities = _create_state_ops_world(client)
        protagonist_id = entities["Protagonista"]["id"]
        ivar_id = entities["Ivar Dalen"]["id"]
        witnesses = [protagonist_id, ivar_id]
        event_defs = [
            EventProposal(
                ref="event-drop-rope",
                kind="object",
                entity_id=protagonist_id,
                description="El protagonista deja la cuerda completa en el suelo del claro.",
                witness_ids=witnesses
            ),
            EventProposal(
                ref="event-transfer-flask",
                kind="object",
                entity_id=protagonist_id,
                description="El protagonista entrega la cantimplora a Ivar.",
                witness_ids=witnesses
            ),
            EventProposal(
                ref="event-wet-shirt",
                kind="object",
                entity_id=protagonist_id,
                description="La camisa del protagonista queda mojada al cruzar el arroyo.",
                witness_ids=witnesses
            )
        ]
        operations = [
            InventoryOperation(
                operation="drop",
                item_name="Cuerda",
                quantity=1,
                carrier_entity_id=protagonist_id,
                location="Claro del bosque",
                reason="Deja la cuerda junto al árbol.",
                event_ref="event-drop-rope"
            ),
            InventoryOperation(
                operation="transfer",
                item_name="Cantimplora",
                quantity=1,
                carrier_entity_id=ivar_id,
                location="Claro del bosque",
                reason="Entrega la cantimplora a Ivar.",
                event_ref="event-transfer-flask"
            ),
            InventoryOperation(
                operation="condition",
                item_name="Camisa",
                quantity=1,
                carrier_entity_id=protagonist_id,
                condition="mojada",
                location="Claro del bosque",
                reason="La camisa se moja al cruzar el arroyo.",
                event_ref="event-wet-shirt"
            )
        ]
        turn_id, applied, pending = _apply_synthetic_result(
            started["session_id"],
            "Dejo la cuerda, entrego la cantimplora a Ivar y cruzo el arroyo",
            NarratorResponse(
                narration="La cuerda queda junto al árbol; Ivar recibe la cantimplora y la camisa termina mojada.",
                events=event_defs,
                inventory_ops=operations
            )
        )
        with database.connection() as conn:
            items = {
                row["item_key"]: dict(row) for row in conn.execute(
                    "SELECT item_key,quantity,condition,carrier_entity_id,location,last_event_id "
                    "FROM inventory_items WHERE session_id=?",
                    (started["session_id"],)
                ).fetchall()
            }
            changes = conn.execute(
                "SELECT status,operation FROM state_changes WHERE session_id=? AND turn_id=? AND field='inventory'",
                (started["session_id"], turn_id)
            ).fetchall()
        assert items["cuerda"]["carrier_entity_id"] == ""
        assert items["cuerda"]["location"] == "Claro del bosque"
        assert items["cantimplora"]["carrier_entity_id"] == ivar_id
        assert items["camisa"]["condition"] == "mojada"
        assert len(changes) == 3
        assert all(row["status"] == "accepted" for row in changes)
        assert len([note for note in applied if "Objeto actualizado" in note or "Estado del objeto actualizado" in note]) == 3
        assert not any("Inventario:" in note for note in pending)



def test_context_preview_reports_lore_triggers_and_budget_without_calling_provider():
    with TestClient(app) as client:
        started = client.post("/api/presets/isekai-sin-destino", json={})
        assert started.status_code == 200, started.text
        session_id = started.json()["session_id"]

        specific = client.post(
            f"/api/sessions/{session_id}/context-preview",
            json={
                "text": "Quiero aprender sobre la corriente Brasa.",
                "visibility": "scene"
            }
        )
        assert specific.status_code == 200, specific.text
        preview = specific.json()
        diagnostics = preview["diagnostics"]
        lore_titles = {entry["title"] for entry in preview["context"]["relevant_lore"]}
        assert "Seis corrientes mágicas" in lore_titles
        matching = next(item for item in diagnostics["selected_lore"] if item["title"] == "Seis corrientes mágicas")
        assert any(hit["source"] == "mensaje actual" and hit["keyword"] == "corriente Brasa" for hit in matching["triggered_by"])
        assert diagnostics["lore_chars_used"] <= diagnostics["lore_chars_budget"]
        assert diagnostics["lore_entries_selected"] <= diagnostics["lore_entries_max"]
        assert len(preview["context"]["world"]["canon_core"]) <= 3050

        accidental = client.post(
            f"/api/sessions/{session_id}/context-preview",
            json={"text": "Entramos en una brasería cercana.", "visibility": "scene"}
        )
        assert accidental.status_code == 200, accidental.text
        accidental_titles = {entry["title"] for entry in accidental.json()["context"]["relevant_lore"]}
        assert "Seis corrientes mágicas" not in accidental_titles
        assert accidental.json()["diagnostics"]["context_characters"] > 0


def test_lorebook_status_filters_rejected_and_unknown_and_prioritizes_confirmed_before_rumor_and_pending():
    with TestClient(app) as client:
        seeded = client.post("/api/demo/seed", json={}).json()
        session_id, world_id = seeded["session_id"], seeded["world_id"]
        entries = [
            ("confirmed", "Hecho confirmado", "confirmed"),
            ("rumor", "Rumor no verificado", "rumor"),
            ("pending", "Propuesta pendiente", "pending"),
            ("rejected", "Entrada rechazada", "rejected"),
            ("unknown", "Estado legado desconocido", "custom_status"),
        ]
        with database.transaction() as conn:
            for external_uid, title, status in entries:
                conn.execute(
                    "INSERT INTO lore_entries(id,world_id,external_uid,title,keywords_json,content,priority,canon_status) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    (
                        uuid.uuid4().hex, world_id, external_uid, title,
                        json.dumps(["torre"]), f"Contenido de {title}.", 10, status,
                    ),
                )

        response = client.post(
            f"/api/sessions/{session_id}/context-preview",
            json={"text": "Quiero investigar la torre.", "visibility": "scene"},
        )
        assert response.status_code == 200, response.text
        payload = response.json()
        lore = payload["context"]["relevant_lore"]
        titles = [item["title"] for item in lore]
        statuses = {item["title"]: item["canon_status"] for item in lore}
        assert titles[:3] == ["Hecho confirmado", "Rumor no verificado", "Propuesta pendiente"]
        assert statuses == {
            "Hecho confirmado": "confirmed",
            "Rumor no verificado": "rumor",
            "Propuesta pendiente": "pending",
        }
        omitted = {
            item["title"]: item["reason"]
            for item in payload["diagnostics"]["omitted_lore_by_limit"]
        }
        assert "rechazada" in omitted["Entrada rechazada"]
        assert "desconocido" in omitted["Estado legado desconocido"]


def test_private_context_preview_requires_present_recipient():
    with TestClient(app) as client:
        started, entities = _create_state_ops_world(client)
        preview = client.post(
            f"/api/sessions/{started['session_id']}/context-preview",
            json={
                "text": "Hola",
                "recipient_id": "",
                "visibility": "private"
            }
        )
        assert preview.status_code == 422
        assert "requiere destinatario" in preview.json()["detail"]



def test_paid_inventory_purchase_debits_local_currency_and_adds_item_atomically():
    with TestClient(app) as client:
        started, entities = _create_state_ops_world(client)
        session_id = started["session_id"]
        protagonist_id = entities["Protagonista"]["id"]
        witnesses = [entities[name]["id"] for name in ("Protagonista", "Maelis Orven", "Ivar Dalen", "Brina Solcor")]
        result = NarratorResponse(
            narration="Pagas dos monedas y recibes una manzana del comerciante.",
            events=[
                EventProposal(
                    ref="event-buy-apple-with-coins",
                    kind="object",
                    entity_id=protagonist_id,
                    description="El protagonista compra una manzana por dos monedas y la recibe.",
                    witness_ids=witnesses
                )
            ],
            inventory_ops=[
                InventoryOperation(
                    operation="acquire",
                    item_name="Manzana",
                    quantity=1,
                    carrier_entity_id=protagonist_id,
                    location="Claro del bosque",
                    reason="Compra explícita por dos monedas.",
                    event_ref="event-buy-apple-with-coins",
                    cost=2,
                    currency_key="monedas"
                )
            ]
        )
        turn_id, applied, pending = _apply_synthetic_result(
            session_id, "Compro una manzana por dos monedas", result
        )
        with database.connection() as conn:
            apple = conn.execute(
                "SELECT quantity FROM inventory_items WHERE session_id=? AND item_key='manzana'",
                (session_id,)
            ).fetchone()
            coins = conn.execute(
                "SELECT quantity FROM resources WHERE session_id=? AND resource_key='monedas'",
                (session_id,)
            ).fetchone()
            changes = conn.execute(
                "SELECT field,status,accepted_value_json FROM state_changes WHERE session_id=? AND turn_id=?",
                (session_id, turn_id)
            ).fetchall()
        assert apple["quantity"] == 3
        assert coins["quantity"] == 3
        assert len(changes) == 2
        assert all(change["status"] == "accepted" for change in changes)
        assert {change["field"] for change in changes} == {"inventory", "resource"}
        assert any("Pagado: 2 Monedas" in note for note in applied)
        assert any("Compra confirmada" in note for note in applied)
        assert not pending


def test_paid_inventory_purchase_with_insufficient_currency_remains_pending_without_mutation():
    with TestClient(app) as client:
        started, entities = _create_state_ops_world(client)
        session_id = started["session_id"]
        protagonist_id = entities["Protagonista"]["id"]
        witnesses = [entities[name]["id"] for name in ("Protagonista", "Maelis Orven", "Ivar Dalen", "Brina Solcor")]
        result = NarratorResponse(
            narration="El comerciante pide seis monedas por una manzana.",
            events=[
                EventProposal(
                    ref="event-buy-expensive-apple",
                    kind="object",
                    entity_id=protagonist_id,
                    description="El protagonista intenta comprar una manzana por seis monedas.",
                    witness_ids=witnesses
                )
            ],
            inventory_ops=[
                InventoryOperation(
                    operation="acquire",
                    item_name="Manzana",
                    quantity=1,
                    carrier_entity_id=protagonist_id,
                    location="Claro del bosque",
                    reason="Compra por seis monedas.",
                    event_ref="event-buy-expensive-apple",
                    cost=6,
                    currency_key="monedas"
                )
            ]
        )
        turn_id, applied, pending = _apply_synthetic_result(
            session_id, "Compro una manzana por seis monedas", result
        )
        with database.connection() as conn:
            apple = conn.execute(
                "SELECT quantity FROM inventory_items WHERE session_id=? AND item_key='manzana'",
                (session_id,)
            ).fetchone()
            coins = conn.execute(
                "SELECT quantity FROM resources WHERE session_id=? AND resource_key='monedas'",
                (session_id,)
            ).fetchone()
            change = conn.execute(
                "SELECT status,reason FROM state_changes WHERE session_id=? AND turn_id=? AND field='inventory'",
                (session_id, turn_id)
            ).fetchone()
        assert apple["quantity"] == 2
        assert coins["quantity"] == 5
        assert change["status"] == "pending"
        assert "Saldo insuficiente" in change["reason"]
        assert any("Inventario:" in note for note in pending)
        assert not any("Pagado:" in note for note in applied)


def test_explicit_work_reward_increases_local_currency_balance():
    with TestClient(app) as client:
        started, entities = _create_state_ops_world(client)
        session_id = started["session_id"]
        protagonist_id = entities["Protagonista"]["id"]
        witnesses = [entities[name]["id"] for name in ("Protagonista", "Maelis Orven", "Ivar Dalen", "Brina Solcor")]
        result = NarratorResponse(
            narration="La posadera te paga cinco monedas como recompensa por el trabajo.",
            events=[
                EventProposal(
                    ref="event-work-reward",
                    kind="resource",
                    entity_id=protagonist_id,
                    description="El protagonista recibe cinco monedas como recompensa por el trabajo.",
                    witness_ids=witnesses
                )
            ],
            resource_ops=[
                ResourceOperation(
                    operation="gain",
                    resource_key="monedas",
                    display_name="Monedas",
                    quantity=5,
                    unit="monedas",
                    reason="Recompensa de trabajo explícita.",
                    event_ref="event-work-reward"
                )
            ]
        )
        turn_id, applied, pending = _apply_synthetic_result(
            session_id, "Cobro cinco monedas como recompensa por el trabajo", result
        )
        with database.connection() as conn:
            coins = conn.execute(
                "SELECT quantity FROM resources WHERE session_id=? AND resource_key='monedas'",
                (session_id,)
            ).fetchone()
            change = conn.execute(
                "SELECT status,accepted_value_json FROM state_changes WHERE session_id=? AND turn_id=? AND field='resource'",
                (session_id, turn_id)
            ).fetchone()
        assert coins["quantity"] == 10
        assert change["status"] == "accepted"
        assert json.loads(change["accepted_value_json"])["quantity"] == 10
        assert any("Recurso ganado: +5 Monedas" in note for note in applied)
        assert not pending





def test_questions_and_denied_actions_cannot_change_economy_inventory_or_use_a_power():
    with TestClient(app) as client:
        started, entities = _create_state_ops_world(client)
        session_id = started["session_id"]
        protagonist_id = entities["Protagonista"]["id"]
        maelis_id = entities["Maelis Orven"]["id"]
        witnesses = [entities[name]["id"] for name in (
            "Protagonista", "Maelis Orven", "Ivar Dalen", "Brina Solcor"
        )]
        with database.transaction() as conn:
            conn.execute(
                "INSERT INTO relationships(id,session_id,from_entity_id,to_entity_id,axis,value,reason) "
                "VALUES(?,?,?,?,?,?,?)",
                (
                    uuid.uuid4().hex, session_id, protagonist_id, maelis_id,
                    "friendship", 50, "Valor inicial confirmado para prueba de negación."
                )
            )

        result = NarratorResponse(
            narration=(
                "El protagonista compra una manzana, recoge una pera, paga dos monedas, "
                "cobra cinco monedas como recompensa y usa Eco contra Maelis."
            ),
            events=[
                EventProposal(
                    ref="denied-buy-apple", kind="object", entity_id=protagonist_id,
                    description="El protagonista compra una manzana por dos monedas y la recibe.",
                    witness_ids=witnesses
                ),
                EventProposal(
                    ref="denied-pickup-pear", kind="object", entity_id=protagonist_id,
                    description="El protagonista encuentra una pera y la recoge del suelo.",
                    witness_ids=witnesses
                ),
                EventProposal(
                    ref="denied-spend-coins", kind="resource", entity_id=protagonist_id,
                    description="El protagonista paga dos monedas.",
                    witness_ids=witnesses
                ),
                EventProposal(
                    ref="denied-gain-coins", kind="resource", entity_id=protagonist_id,
                    description="El protagonista recibe cinco monedas como recompensa.",
                    witness_ids=witnesses
                ),
                EventProposal(
                    ref="denied-use-eco", kind="power", entity_id=maelis_id,
                    description="El protagonista usa Eco sobre Maelis.",
                    witness_ids=witnesses
                )
            ],
            state_changes=[
                StateChangeProposal(
                    ref="denied-eco-friendship", entity_id=maelis_id, field="friendship",
                    operation="delta", numeric_value=-10, text_value="",
                    reason="El narrador afirma que Eco afecta el vínculo.",
                    event_ref="denied-use-eco", requires_approval=False
                )
            ],
            inventory_ops=[
                InventoryOperation(
                    operation="acquire", item_name="Manzana", quantity=1,
                    carrier_entity_id=protagonist_id, location="Claro del bosque",
                    reason="Compra generada por el narrador.", event_ref="denied-buy-apple",
                    cost=2, currency_key="monedas"
                ),
                InventoryOperation(
                    operation="acquire", item_name="Pera", quantity=1,
                    carrier_entity_id=protagonist_id, location="Claro del bosque",
                    reason="Hallazgo generado por el narrador.", event_ref="denied-pickup-pear"
                )
            ],
            resource_ops=[
                ResourceOperation(
                    operation="spend", resource_key="monedas", display_name="Monedas",
                    quantity=2, unit="monedas", reason="El narrador afirma que pagó.",
                    event_ref="denied-spend-coins"
                ),
                ResourceOperation(
                    operation="gain", resource_key="monedas", display_name="Monedas",
                    quantity=5, unit="monedas", reason="El narrador afirma que cobró.",
                    event_ref="denied-gain-coins"
                )
            ],
            power_uses=[
                PowerUseProposal(
                    ability_key="eco", target_entity_id=maelis_id, event_ref="denied-use-eco",
                    result="El narrador afirma que Eco se usó.", cost=1
                )
            ]
        )

        user_text = (
            "¿Puedo comprar una manzana, recoger una pera, pagar dos monedas, "
            "cobrar cinco monedas y usar Eco contra Maelis? "
            "No compro la manzana, no recojo la pera, no pago ni cobro monedas y no uso Eco contra Maelis."
        )
        turn_id, applied, pending = _apply_synthetic_result(session_id, user_text, result)

        with database.connection() as conn:
            apple = conn.execute(
                "SELECT quantity FROM inventory_items WHERE session_id=? AND item_key='manzana'",
                (session_id,)
            ).fetchone()
            pear = conn.execute(
                "SELECT quantity FROM inventory_items WHERE session_id=? AND item_key='pera'",
                (session_id,)
            ).fetchone()
            coins = conn.execute(
                "SELECT quantity FROM resources WHERE session_id=? AND resource_key='monedas'",
                (session_id,)
            ).fetchone()
            friendship = conn.execute(
                "SELECT value FROM relationships WHERE session_id=? AND to_entity_id=? AND axis='friendship'",
                (session_id, maelis_id)
            ).fetchone()
            power_count = conn.execute(
                "SELECT COUNT(*) AS n FROM ability_uses WHERE session_id=? AND target_entity_id=?",
                (session_id, maelis_id)
            ).fetchone()["n"]
            event_statuses = {
                row["external_ref"]: row["status"]
                for row in conn.execute(
                    "SELECT external_ref,status FROM events WHERE session_id=? AND turn_id=?",
                    (session_id, turn_id)
                ).fetchall()
            }
            changes = conn.execute(
                "SELECT status FROM state_changes WHERE session_id=? AND turn_id=?",
                (session_id, turn_id)
            ).fetchall()

        assert apple["quantity"] == 2
        assert pear is None
        assert coins["quantity"] == 5
        assert friendship["value"] == 50
        assert power_count == 0
        assert event_statuses == {
            "denied-buy-apple": "pending",
            "denied-pickup-pear": "pending",
            "denied-spend-coins": "pending",
            "denied-gain-coins": "pending",
            "denied-use-eco": "pending"
        }
        assert all(change["status"] == "pending" for change in changes)
        assert not any("Pagado:" in note or "Recurso gastado:" in note or "Recurso ganado:" in note for note in applied)
        assert len(pending) >= 5


def test_payment_for_another_purpose_does_not_authorize_a_denied_purchase():
    with TestClient(app) as client:
        started, entities = _create_state_ops_world(client)
        session_id = started["session_id"]
        protagonist_id = entities["Protagonista"]["id"]
        witnesses = [entities[name]["id"] for name in (
            "Protagonista", "Maelis Orven", "Ivar Dalen", "Brina Solcor"
        )]
        result = NarratorResponse(
            narration="El protagonista compra una manzana y paga la posada.",
            events=[
                EventProposal(
                    ref="cross-item-denied-apple", kind="object", entity_id=protagonist_id,
                    description="El protagonista compra una manzana por dos monedas.",
                    witness_ids=witnesses
                ),
                EventProposal(
                    ref="cross-item-inn-payment", kind="resource", entity_id=protagonist_id,
                    description="El protagonista paga dos monedas por la posada.",
                    witness_ids=witnesses
                )
            ],
            inventory_ops=[
                InventoryOperation(
                    operation="acquire", item_name="Manzana", quantity=1,
                    carrier_entity_id=protagonist_id, location="Claro del bosque",
                    reason="El narrador afirma que hubo una compra.",
                    event_ref="cross-item-denied-apple", cost=2, currency_key="monedas"
                )
            ],
            resource_ops=[
                ResourceOperation(
                    operation="spend", resource_key="monedas", display_name="Monedas",
                    quantity=2, unit="monedas", reason="Pago de alojamiento.",
                    event_ref="cross-item-inn-payment"
                )
            ]
        )
        turn_id, applied, pending = _apply_synthetic_result(
            session_id,
            "No compro la manzana pero pago dos monedas por la posada.",
            result
        )
        with database.connection() as conn:
            apple = conn.execute(
                "SELECT quantity FROM inventory_items WHERE session_id=? AND item_key='manzana'",
                (session_id,)
            ).fetchone()
            coins = conn.execute(
                "SELECT quantity FROM resources WHERE session_id=? AND resource_key='monedas'",
                (session_id,)
            ).fetchone()
            events = {
                row["external_ref"]: row["status"]
                for row in conn.execute(
                    "SELECT external_ref,status FROM events WHERE session_id=? AND turn_id=?",
                    (session_id, turn_id)
                ).fetchall()
            }
        assert apple["quantity"] == 2
        assert coins["quantity"] == 3
        assert events["cross-item-denied-apple"] == "pending"
        assert events["cross-item-inn-payment"] == "recorded"
        assert any("Recurso gastado: -2 Monedas" in note for note in applied)
        assert any("Inventario:" in note for note in pending)


def test_conditional_purchase_question_does_not_authorize_narrator_claim():
    with TestClient(app) as client:
        started, entities = _create_state_ops_world(client)
        session_id = started["session_id"]
        protagonist_id = entities["Protagonista"]["id"]
        witnesses = [entities[name]["id"] for name in (
            "Protagonista", "Maelis Orven", "Ivar Dalen", "Brina Solcor"
        )]
        result = NarratorResponse(
            narration="El narrador afirma que la manzana fue comprada.",
            events=[
                EventProposal(
                    ref="conditional-apple-purchase", kind="object",
                    entity_id=protagonist_id,
                    description="El protagonista compra una manzana por dos monedas.",
                    witness_ids=witnesses
                )
            ],
            inventory_ops=[
                InventoryOperation(
                    operation="acquire", item_name="Manzana", quantity=1,
                    carrier_entity_id=protagonist_id, location="Claro del bosque",
                    reason="Compra afirmada únicamente por el narrador.",
                    event_ref="conditional-apple-purchase", cost=2, currency_key="monedas"
                )
            ]
        )
        turn_id, applied, pending = _apply_synthetic_result(
            session_id,
            "Si compro una manzana por dos monedas, ¿me alcanza el dinero?",
            result
        )
        with database.connection() as conn:
            apple = conn.execute(
                "SELECT quantity FROM inventory_items WHERE session_id=? AND item_key='manzana'",
                (session_id,)
            ).fetchone()
            coins = conn.execute(
                "SELECT quantity FROM resources WHERE session_id=? AND resource_key='monedas'",
                (session_id,)
            ).fetchone()
            event = conn.execute(
                "SELECT status FROM events WHERE session_id=? AND turn_id=? AND external_ref=?",
                (session_id, turn_id, "conditional-apple-purchase")
            ).fetchone()
            change = conn.execute(
                "SELECT status FROM state_changes WHERE session_id=? AND turn_id=? AND field='inventory'",
                (session_id, turn_id)
            ).fetchone()
        assert apple["quantity"] == 2
        assert coins["quantity"] == 5
        assert event["status"] == "pending"
        assert change["status"] == "pending"
        assert not any("Compra confirmada" in note for note in applied)
        assert any("Inventario:" in note for note in pending)


def test_contradictory_narrator_relationship_changes_remain_pending():
    with TestClient(app) as client:
        started, entities = _create_state_ops_world(client)
        session_id = started["session_id"]
        protagonist_id = entities["Protagonista"]["id"]
        maelis_id = entities["Maelis Orven"]["id"]
        witnesses = [entities[name]["id"] for name in (
            "Protagonista", "Maelis Orven", "Ivar Dalen", "Brina Solcor"
        )]
        with database.transaction() as conn:
            conn.execute(
                "INSERT INTO relationships(id,session_id,from_entity_id,to_entity_id,axis,value,reason) "
                "VALUES(?,?,?,?,?,?,?)",
                (
                    uuid.uuid4().hex, session_id, protagonist_id, maelis_id,
                    "friendship", 50, "Valor confirmado inicial."
                )
            )
        result = NarratorResponse(
            narration="La misma respuesta afirma tanto una mejora como un empeoramiento del vínculo.",
            events=[
                EventProposal(
                    ref="contradictory-relation-positive", kind="dialogue",
                    entity_id=maelis_id, description="Maelis expresa mayor confianza.",
                    witness_ids=witnesses
                ),
                EventProposal(
                    ref="contradictory-relation-negative", kind="dialogue",
                    entity_id=maelis_id, description="Maelis pierde confianza por la misma acción.",
                    witness_ids=witnesses
                )
            ],
            state_changes=[
                StateChangeProposal(
                    ref="friendship-up", entity_id=maelis_id, field="friendship",
                    operation="delta", numeric_value=5, text_value="",
                    reason="Propuesta positiva del narrador.",
                    event_ref="contradictory-relation-positive", requires_approval=False
                ),
                StateChangeProposal(
                    ref="friendship-down", entity_id=maelis_id, field="friendship",
                    operation="delta", numeric_value=-7, text_value="",
                    reason="Propuesta contradictoria del narrador.",
                    event_ref="contradictory-relation-negative", requires_approval=False
                )
            ]
        )
        turn_id, applied, pending = _apply_synthetic_result(
            session_id, "Le pregunto a Maelis cómo se encuentra.", result
        )
        with database.connection() as conn:
            friendship = conn.execute(
                "SELECT value FROM relationships WHERE session_id=? AND from_entity_id=? "
                "AND to_entity_id=? AND axis='friendship'",
                (session_id, protagonist_id, maelis_id)
            ).fetchone()
            changes = conn.execute(
                "SELECT status,reason FROM state_changes WHERE session_id=? AND turn_id=? "
                "AND field='friendship' ORDER BY external_ref",
                (session_id, turn_id)
            ).fetchall()
        assert friendship["value"] == 50
        assert len(changes) == 2
        assert all(row["status"] == "pending" for row in changes)
        assert all("mismo eje de relación" in row["reason"] for row in changes)
        assert not any("friendship de" in note for note in applied)
        assert len(pending) >= 2


def test_paid_purchase_api_retry_is_idempotent(monkeypatch):
    with TestClient(app) as client:
        started, entities = _create_state_ops_world(client)
        session_id = started["session_id"]
        protagonist_id = entities["Protagonista"]["id"]
        provider_state = {"calls": 0}

        class PurchaseProvider:
            name = "mock"

            async def generate(self, payload):
                provider_state["calls"] += 1
                audience = list(payload["context"]["audience_ids"])
                return NarratorResponse(
                    narration="Pagas dos monedas y recibes una manzana.",
                    events=[
                        EventProposal(
                            ref="api-purchase-apple",
                            kind="object",
                            entity_id=protagonist_id,
                            description="El protagonista compra una manzana por dos monedas y la recibe.",
                            witness_ids=audience
                        )
                    ],
                    inventory_ops=[
                        InventoryOperation(
                            operation="acquire",
                            item_name="Manzana",
                            quantity=1,
                            carrier_entity_id=protagonist_id,
                            location="Claro del bosque",
                            reason="Compra explícita por dos monedas.",
                            event_ref="api-purchase-apple",
                            cost=2,
                            currency_key="monedas"
                        )
                    ]
                )

        monkeypatch.setattr(main_module, "make_provider", lambda provider_name, settings: PurchaseProvider())
        payload = {
            "request_id": "purchase-api-idempotency-001",
            "text": "Compro una manzana por dos monedas",
            "provider": "mock",
            "visibility": "scene"
        }
        first = client.post(f"/api/sessions/{session_id}/turns", json=payload)
        assert first.status_code == 200, first.text
        assert first.json()["replayed"] is False
        assert provider_state["calls"] == 1

        retry = client.post(f"/api/sessions/{session_id}/turns", json=payload)
        assert retry.status_code == 200, retry.text
        assert retry.json()["replayed"] is True
        assert retry.json()["turn_id"] == first.json()["turn_id"]
        assert provider_state["calls"] == 1

        with database.connection() as conn:
            coins = conn.execute(
                "SELECT quantity FROM resources WHERE session_id=? AND resource_key='monedas'",
                (session_id,)
            ).fetchone()
            apple = conn.execute(
                "SELECT quantity FROM inventory_items WHERE session_id=? AND item_key='manzana'",
                (session_id,)
            ).fetchone()
            changes = conn.execute(
                "SELECT field,status FROM state_changes WHERE session_id=? AND turn_id=?",
                (session_id, first.json()["turn_id"])
            ).fetchall()
            messages = conn.execute(
                "SELECT COUNT(*) AS n FROM messages WHERE session_id=? AND turn_id=?",
                (session_id, first.json()["turn_id"])
            ).fetchone()
        assert coins["quantity"] == 3
        assert apple["quantity"] == 3
        assert messages["n"] == 2
        assert len(changes) == 2
        assert all(change["status"] == "accepted" for change in changes)



def test_explicit_resource_expense_applies_only_when_balance_is_sufficient():
    with TestClient(app) as client:
        started, entities = _create_state_ops_world(client)
        session_id = started["session_id"]
        protagonist_id = entities["Protagonista"]["id"]
        witnesses = [entities[name]["id"] for name in ("Protagonista", "Maelis Orven", "Ivar Dalen", "Brina Solcor")]

        affordable = NarratorResponse(
            narration="Pagas dos monedas por pasar la noche en la posada.",
            events=[
                EventProposal(
                    ref="event-inn-cost",
                    kind="resource",
                    entity_id=protagonist_id,
                    description="El protagonista paga dos monedas por el alojamiento en la posada.",
                    witness_ids=witnesses
                )
            ],
            resource_ops=[
                ResourceOperation(
                    operation="spend",
                    resource_key="monedas",
                    display_name="Monedas",
                    quantity=2,
                    unit="monedas",
                    reason="Pago explícito del alojamiento.",
                    event_ref="event-inn-cost"
                )
            ]
        )
        turn_a, applied_a, pending_a = _apply_synthetic_result(
            session_id, "Pago dos monedas por el alojamiento", affordable
        )
        with database.connection() as conn:
            balance = conn.execute(
                "SELECT quantity FROM resources WHERE session_id=? AND resource_key='monedas'",
                (session_id,)
            ).fetchone()
            change_a = conn.execute(
                "SELECT status FROM state_changes WHERE session_id=? AND turn_id=? AND field='resource'",
                (session_id, turn_a)
            ).fetchone()
        assert balance["quantity"] == 3
        assert change_a["status"] == "accepted"
        assert any("Recurso gastado: -2 Monedas" in note for note in applied_a)
        assert not pending_a

        unaffordable = NarratorResponse(
            narration="El posadero exige cuatro monedas adicionales.",
            events=[
                EventProposal(
                    ref="event-extra-inn-cost",
                    kind="resource",
                    entity_id=protagonist_id,
                    description="El protagonista intenta pagar cuatro monedas adicionales por el alojamiento.",
                    witness_ids=witnesses
                )
            ],
            resource_ops=[
                ResourceOperation(
                    operation="spend",
                    resource_key="monedas",
                    display_name="Monedas",
                    quantity=4,
                    unit="monedas",
                    reason="Pago solicitado superior al saldo restante.",
                    event_ref="event-extra-inn-cost"
                )
            ]
        )
        turn_b, applied_b, pending_b = _apply_synthetic_result(
            session_id, "Pago cuatro monedas por el alojamiento", unaffordable
        )
        with database.connection() as conn:
            balance_after = conn.execute(
                "SELECT quantity FROM resources WHERE session_id=? AND resource_key='monedas'",
                (session_id,)
            ).fetchone()
            change_b = conn.execute(
                "SELECT status,reason FROM state_changes WHERE session_id=? AND turn_id=? AND field='resource'",
                (session_id, turn_b)
            ).fetchone()
        assert balance_after["quantity"] == 3
        assert change_b["status"] == "pending"
        assert "Saldo insuficiente" in change_b["reason"]
        assert any("Recurso:" in note for note in pending_b)
        assert not any("Recurso gastado:" in note for note in applied_b)



def test_undo_latest_turn_restores_state_and_allows_safe_regeneration(monkeypatch):
    with TestClient(app) as client:
        started, entities = _create_state_ops_world(client)
        session_id = started["session_id"]
        protagonist_id = entities["Protagonista"]["id"]
        provider_state = {"calls": 0}

        class PurchaseProvider:
            name = "mock"

            async def generate(self, payload):
                provider_state["calls"] += 1
                return NarratorResponse(
                    narration="Pagas dos monedas y recibes una manzana. Transcurren unos minutos.",
                    elapsed_minutes=7,
                    events=[
                        EventProposal(
                            ref="undo-purchase-apple",
                            kind="object",
                            entity_id=protagonist_id,
                            description="El protagonista compra una manzana por dos monedas y la recibe.",
                            witness_ids=list(payload["context"]["audience_ids"])
                        )
                    ],
                    inventory_ops=[
                        InventoryOperation(
                            operation="acquire",
                            item_name="Manzana",
                            quantity=1,
                            carrier_entity_id=protagonist_id,
                            location="Claro del bosque",
                            reason="Compra explícita por dos monedas.",
                            event_ref="undo-purchase-apple",
                            cost=2,
                            currency_key="monedas"
                        )
                    ]
                )

        monkeypatch.setattr(main_module, "make_provider", lambda provider_name, settings: PurchaseProvider())
        payload = {
            "request_id": "undo-purchase-flow-001",
            "text": "Compro una manzana por dos monedas",
            "provider": "mock",
            "visibility": "scene"
        }
        played = client.post(f"/api/sessions/{session_id}/turns", json=payload)
        assert played.status_code == 200, played.text
        turn_id = played.json()["turn_id"]
        assert played.json()["state"]["state"]["time_label"].endswith("08:07")
        assert provider_state["calls"] == 1

        # Simulate a legacy pre-turn snapshot from an older app version. Since no
        # state-changing approval happened after this turn, safe undo remains available.
        with database.transaction() as conn:
            snapshot_row = conn.execute(
                "SELECT state_json FROM snapshots WHERE session_id=? AND turn_id=?",
                (session_id, turn_id)
            ).fetchone()
            legacy_snapshot = json.loads(snapshot_row["state_json"])
            legacy_snapshot.pop("_post_turn_state_hash", None)
            conn.execute(
                "UPDATE snapshots SET state_json=? WHERE session_id=? AND turn_id=?",
                (json.dumps(legacy_snapshot, ensure_ascii=False, separators=(",", ":")),
                 session_id, turn_id)
            )

        undone = client.post(f"/api/sessions/{session_id}/turns/{turn_id}/undo", json={})
        assert undone.status_code == 200, undone.text
        undo_data = undone.json()
        assert undo_data["undone"] is True
        assert undo_data["user_text"] == payload["text"]
        assert undo_data["state"]["state"]["time_label"].endswith("08:00")
        assert next(row for row in undo_data["state"]["resources"] if row["resource_key"] == "monedas")["quantity"] == 5
        assert next(row for row in undo_data["state"]["inventory"] if row["display_name"] == "Manzana")["quantity"] == 2

        with database.connection() as conn:
            audit_events = conn.execute(
                "SELECT status,description FROM events WHERE session_id=? AND turn_id=?",
                (session_id, undo_data["audit_turn_id"])
            ).fetchall()
            audit_changes = conn.execute(
                "SELECT status,reason FROM state_changes WHERE session_id=? AND turn_id=?",
                (session_id, undo_data["audit_turn_id"])
            ).fetchall()
            messages = conn.execute(
                "SELECT role,generation_status FROM messages WHERE session_id=? AND turn_id=?",
                (session_id, turn_id)
            ).fetchall()
        assert audit_events and all(row["status"] == "rejected" for row in audit_events)
        assert all("Turno anulado" in row["description"] for row in audit_events)
        assert len(audit_changes) == 2 and all(row["status"] == "rejected" for row in audit_changes)
        assert all(row["generation_status"] == "undone" for row in messages)
        assert provider_state["calls"] == 1

        # Reusing the same request id is safe because the previous effects/events
        # were detached into an audit id and the pre-turn snapshot is still available.
        regenerated = client.post(f"/api/sessions/{session_id}/turns", json=payload)
        assert regenerated.status_code == 200, regenerated.text
        assert regenerated.json()["replayed"] is False
        assert regenerated.json()["turn_id"] == turn_id
        assert provider_state["calls"] == 2
        assert regenerated.json()["state"]["state"]["time_label"].endswith("08:07")
        assert next(row for row in regenerated.json()["state"]["resources"] if row["resource_key"] == "monedas")["quantity"] == 3
        assert next(row for row in regenerated.json()["state"]["inventory"] if row["display_name"] == "Manzana")["quantity"] == 3



def test_proposal_and_event_reviews_are_blocked_while_turn_is_processing(monkeypatch):
    with TestClient(app) as client:
        started, entities = _create_state_ops_world(client)
        session_id = started["session_id"]
        maelis_id = entities["Maelis Orven"]["id"]

        class ReviewProvider:
            name = "mock"

            async def generate(self, payload):
                witnesses = list(payload["context"]["audience_ids"])
                return NarratorResponse(
                    narration="Maelis habla de sus recuerdos y el grupo escucha.",
                    elapsed_minutes=3,
                    events=[
                        EventProposal(
                            ref="review-source-dialogue",
                            kind="dialogue",
                            entity_id=maelis_id,
                            description="Maelis conversa con el protagonista sobre el camino.",
                            witness_ids=witnesses
                        ),
                        EventProposal(
                            ref="review-pending-power",
                            kind="power",
                            entity_id=maelis_id,
                            description="Se afirma sin autorización que se usó un poder sobre Maelis.",
                            witness_ids=witnesses
                        )
                    ],
                    state_changes=[
                        StateChangeProposal(
                            ref="review-pending-friendship",
                            entity_id=maelis_id,
                            field="friendship",
                            operation="delta",
                            numeric_value=5,
                            text_value="",
                            reason="El cambio de relación requiere confirmación manual.",
                            event_ref="review-source-dialogue",
                            requires_approval=True
                        )
                    ]
                )

        monkeypatch.setattr(
            main_module, "make_provider",
            lambda provider_name, settings: ReviewProvider()
        )
        first = client.post(
            f"/api/sessions/{session_id}/turns",
            json={
                "request_id": "review-race-seed-001",
                "text": "Hablo con Maelis sobre el camino.",
                "provider": "mock"
            }
        )
        assert first.status_code == 200, first.text
        turn_id = first.json()["turn_id"]

        with database.transaction() as conn:
            pending_change = conn.execute(
                "SELECT id,status FROM state_changes WHERE session_id=? AND turn_id=? "
                "AND external_ref='review-pending-friendship'",
                (session_id, turn_id)
            ).fetchone()
            pending_event = conn.execute(
                "SELECT id,status FROM events WHERE session_id=? AND turn_id=? "
                "AND external_ref='review-pending-power'",
                (session_id, turn_id)
            ).fetchone()
            source_event = conn.execute(
                "SELECT status FROM events WHERE session_id=? AND turn_id=? "
                "AND external_ref='review-source-dialogue'",
                (session_id, turn_id)
            ).fetchone()
        assert pending_change is not None and pending_change["status"] == "pending"
        assert pending_event is not None and pending_event["status"] == "pending"
        assert source_event is not None and source_event["status"] == "recorded"

        # A persisted processing marker is exactly what submit_turn leaves while
        # the provider runs outside the SQLite write transaction.
        processing_turn_id = "review-race-processing-" + uuid.uuid4().hex
        with database.transaction() as conn:
            next_index = conn.execute(
                "SELECT COALESCE(MAX(turn_index),0)+1 AS n FROM messages WHERE session_id=?",
                (session_id,)
            ).fetchone()["n"]
            conn.execute(
                "INSERT INTO messages(id,session_id,turn_id,client_request_id,turn_index,role,"
                "recipient_entity_id,content,provider,generation_status,metadata_json) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    uuid.uuid4().hex, session_id, processing_turn_id,
                    "review-race-processing-" + uuid.uuid4().hex, next_index, "user", "",
                    "Turno simulado en proceso", "mock", "processing",
                    json.dumps({"visibility": "scene", "audience_ids": list(entities[name]["id"] for name in entities)})
                )
            )

        actions = [
            (f"/api/sessions/{session_id}/changes/{pending_change['id']}/approve", {"initial_value": 50}),
            (f"/api/sessions/{session_id}/changes/{pending_change['id']}/reject", {}),
            (f"/api/sessions/{session_id}/events/{pending_event['id']}/approve", {}),
            (f"/api/sessions/{session_id}/events/{pending_event['id']}/reject", {})
        ]
        for url, body in actions:
            response = client.post(url, json=body)
            assert response.status_code == 409, (url, response.text)
            assert "turno en curso" in response.json()["detail"].casefold()

        with database.connection() as conn:
            still_pending_change = conn.execute(
                "SELECT status FROM state_changes WHERE id=?", (pending_change["id"],)
            ).fetchone()
            still_pending_event = conn.execute(
                "SELECT status FROM events WHERE id=?", (pending_event["id"],)
            ).fetchone()
            relationship_during_turn = conn.execute(
                "SELECT value FROM relationships WHERE session_id=? AND to_entity_id=? AND axis='friendship'",
                (session_id, maelis_id)
            ).fetchone()
        assert still_pending_change["status"] == "pending"
        assert still_pending_event["status"] == "pending"
        assert relationship_during_turn is None

        with database.transaction() as conn:
            conn.execute(
                "UPDATE messages SET generation_status='failed' "
                "WHERE session_id=? AND turn_id=? AND role='user'",
                (session_id, processing_turn_id)
            )

        approved_event = client.post(
            f"/api/sessions/{session_id}/events/{pending_event['id']}/approve",
            json={}
        )
        assert approved_event.status_code == 200, approved_event.text
        approved_change = client.post(
            f"/api/sessions/{session_id}/changes/{pending_change['id']}/approve",
            json={"initial_value": 50}
        )
        assert approved_change.status_code == 200, approved_change.text
        assert approved_change.json()["accepted_value"] == 55


def test_undo_refuses_to_overwrite_a_later_approved_state_change(monkeypatch):
    with TestClient(app) as client:
        started, entities = _create_state_ops_world(client)
        session_id = started["session_id"]
        maelis_id = entities["Maelis Orven"]["id"]
        provider_state = {"calls": 0}

        class RelationshipProvider:
            name = "mock"

            async def generate(self, payload):
                provider_state["calls"] += 1
                if provider_state["calls"] == 1:
                    return NarratorResponse(
                        narration="Maelis escucha al protagonista hablar con sinceridad.",
                        elapsed_minutes=5,
                        events=[
                            EventProposal(
                                ref="pending-friendship-source",
                                kind="dialogue",
                                entity_id=maelis_id,
                                description="El protagonista conversa con Maelis sobre la ayuda recibida.",
                                witness_ids=list(payload["context"]["audience_ids"])
                            )
                        ],
                        state_changes=[
                            StateChangeProposal(
                                ref="pending-friendship-change",
                                entity_id=maelis_id,
                                field="friendship",
                                operation="delta",
                                numeric_value=5,
                                text_value="",
                                reason="La conversación puede mejorar la amistad, pero requiere aprobación.",
                                event_ref="pending-friendship-source",
                                requires_approval=True
                            )
                        ]
                    )
                return NarratorResponse(
                    narration="El grupo continúa caminando unos minutos.",
                    elapsed_minutes=7
                )

        monkeypatch.setattr(
            main_module, "make_provider",
            lambda provider_name, settings: RelationshipProvider()
        )

        first = client.post(
            f"/api/sessions/{session_id}/turns",
            json={
                "request_id": "ghost-approval-turn-001",
                "text": "Le digo a Maelis que agradezco su ayuda.",
                "provider": "mock"
            }
        )
        assert first.status_code == 200, first.text
        first_turn_id = first.json()["turn_id"]
        assert first.json()["state"]["state"]["time_label"].endswith("08:05")

        with database.connection() as conn:
            pending_change = conn.execute(
                "SELECT id,status FROM state_changes WHERE session_id=? AND turn_id=? "
                "AND external_ref='pending-friendship-change'",
                (session_id, first_turn_id)
            ).fetchone()
        assert pending_change is not None
        assert pending_change["status"] == "pending"

        second = client.post(
            f"/api/sessions/{session_id}/turns",
            json={
                "request_id": "ghost-approval-turn-002",
                "text": "Seguimos caminando por el claro.",
                "provider": "mock"
            }
        )
        assert second.status_code == 200, second.text
        second_turn_id = second.json()["turn_id"]
        assert second.json()["state"]["state"]["time_label"].endswith("08:12")
        assert provider_state["calls"] == 2

        approved = client.post(
            f"/api/sessions/{session_id}/changes/{pending_change['id']}/approve",
            json={"initial_value": 50}
        )
        assert approved.status_code == 200, approved.text
        assert approved.json()["accepted_value"] == 55

        with database.connection() as conn:
            relationship_before_undo = conn.execute(
                "SELECT value FROM relationships WHERE session_id=? "
                "AND to_entity_id=? AND axis='friendship'",
                (session_id, maelis_id)
            ).fetchone()
            change_before_undo = conn.execute(
                "SELECT status FROM state_changes WHERE id=?",
                (pending_change["id"],)
            ).fetchone()
        assert relationship_before_undo is not None
        assert relationship_before_undo["value"] == 55
        assert change_before_undo["status"] == "accepted"

        # Undoing turn B must refuse to roll back the approved relationship change
        # that happened after B. The audit row for A must not claim a change that
        # is missing from the authoritative state.
        undo = client.post(
            f"/api/sessions/{session_id}/turns/{second_turn_id}/undo",
            json={}
        )
        assert undo.status_code == 409, undo.text
        assert "estado de la partida cambió" in undo.json()["detail"].casefold()
        assert provider_state["calls"] == 2

        # Simulate a pre-upgrade backup that has the old pre-turn snapshot but no
        # post-state hash. Legacy undo must still detect the later accepted approval
        # from the audit log and fail closed.
        with database.transaction() as conn:
            snapshot_row = conn.execute(
                "SELECT state_json FROM snapshots WHERE session_id=? AND turn_id=?",
                (session_id, second_turn_id)
            ).fetchone()
            legacy_snapshot = json.loads(snapshot_row["state_json"])
            legacy_snapshot.pop("_post_turn_state_hash", None)
            conn.execute(
                "UPDATE snapshots SET state_json=? WHERE session_id=? AND turn_id=?",
                (json.dumps(legacy_snapshot, ensure_ascii=False, separators=(",", ":")),
                 session_id, second_turn_id)
            )

        legacy_undo = client.post(
            f"/api/sessions/{session_id}/turns/{second_turn_id}/undo",
            json={}
        )
        assert legacy_undo.status_code == 409, legacy_undo.text
        assert "instantánea antigua" in legacy_undo.json()["detail"].casefold()
        assert provider_state["calls"] == 2

        current = client.get(f"/api/sessions/{session_id}/state").json()
        assert current["state"]["time_label"].endswith("08:12")
        with database.connection() as conn:
            relationship_after_undo = conn.execute(
                "SELECT value FROM relationships WHERE session_id=? "
                "AND to_entity_id=? AND axis='friendship'",
                (session_id, maelis_id)
            ).fetchone()
            change_after_undo = conn.execute(
                "SELECT status FROM state_changes WHERE id=?",
                (pending_change["id"],)
            ).fetchone()
        assert relationship_after_undo is not None
        assert relationship_after_undo["value"] == 55
        assert change_after_undo["status"] == "accepted"


def test_undone_turn_cannot_be_regenerated_after_a_later_turn(monkeypatch):
    with TestClient(app) as client:
        started, _entities = _create_state_ops_world(client)
        session_id = started["session_id"]
        provider_state = {"calls": 0}

        class ClockProvider:
            name = "mock"

            async def generate(self, payload):
                provider_state["calls"] += 1
                is_first = "primer turno" in payload["user_message"].casefold()
                elapsed = 5 if is_first else 7
                return NarratorResponse(
                    narration=f"El tiempo avanza {elapsed} minutos.",
                    elapsed_minutes=elapsed
                )

        monkeypatch.setattr(
            main_module, "make_provider",
            lambda provider_name, settings: ClockProvider()
        )
        first_payload = {
            "request_id": "ghost-retry-turn-001",
            "text": "Avanzo cinco minutos en el primer turno",
            "provider": "mock"
        }
        first = client.post(
            f"/api/sessions/{session_id}/turns",
            json=first_payload
        )
        assert first.status_code == 200, first.text
        turn_id = first.json()["turn_id"]
        assert first.json()["state"]["state"]["time_label"].endswith("08:05")

        undone = client.post(
            f"/api/sessions/{session_id}/turns/{turn_id}/undo",
            json={}
        )
        assert undone.status_code == 200, undone.text
        assert undone.json()["state"]["state"]["time_label"].endswith("08:00")

        second = client.post(
            f"/api/sessions/{session_id}/turns",
            json={
                "request_id": "ghost-retry-turn-002",
                "text": "Avanzo siete minutos en el segundo turno",
                "provider": "mock"
            }
        )
        assert second.status_code == 200, second.text
        assert second.json()["state"]["state"]["time_label"].endswith("08:07")
        assert provider_state["calls"] == 2

        # The original request must be refused without calling the provider or
        # applying its stale pre-turn snapshot after a newer turn has happened.
        stale_retry = client.post(
            f"/api/sessions/{session_id}/turns",
            json=first_payload
        )
        assert stale_retry.status_code == 409, stale_retry.text
        assert "turnos posteriores" in stale_retry.json()["detail"]
        assert provider_state["calls"] == 2

        current = client.get(f"/api/sessions/{session_id}/state").json()
        assert current["state"]["time_label"].endswith("08:07")
        with database.connection() as conn:
            original_user = conn.execute(
                "SELECT generation_status FROM messages "
                "WHERE session_id=? AND client_request_id=? AND role='user'",
                (session_id, first_payload["request_id"])
            ).fetchone()
        assert original_user["generation_status"] == "undone"


def test_failed_turn_cannot_be_retried_after_a_later_turn(monkeypatch):
    with TestClient(app) as client:
        started, _entities = _create_state_ops_world(client)
        session_id = started["session_id"]
        provider_state = {"calls": 0, "failed_once": False}

        class FlakyClockProvider:
            name = "mock"

            async def generate(self, payload):
                provider_state["calls"] += 1
                user_text = payload["user_message"].casefold()
                if "primer turno fallido" in user_text and not provider_state["failed_once"]:
                    provider_state["failed_once"] = True
                    raise main_module.ProviderError("Fallo simulado del proveedor.")
                elapsed = 5 if "primer turno fallido" in user_text else 7
                return NarratorResponse(
                    narration=f"El tiempo avanza {elapsed} minutos.",
                    elapsed_minutes=elapsed
                )

        monkeypatch.setattr(
            main_module, "make_provider",
            lambda provider_name, settings: FlakyClockProvider()
        )
        first_payload = {
            "request_id": "ghost-failed-retry-001",
            "text": "Avanzo cinco minutos en el primer turno fallido",
            "provider": "mock"
        }
        first = client.post(
            f"/api/sessions/{session_id}/turns",
            json=first_payload
        )
        assert first.status_code == 502, first.text
        assert provider_state["calls"] == 1
        assert client.get(f"/api/sessions/{session_id}/state").json()["state"]["time_label"].endswith("08:00")

        second = client.post(
            f"/api/sessions/{session_id}/turns",
            json={
                "request_id": "ghost-failed-retry-002",
                "text": "Avanzo siete minutos en el segundo turno",
                "provider": "mock"
            }
        )
        assert second.status_code == 200, second.text
        assert second.json()["state"]["state"]["time_label"].endswith("08:07")
        assert provider_state["calls"] == 2

        stale_retry = client.post(
            f"/api/sessions/{session_id}/turns",
            json=first_payload
        )
        assert stale_retry.status_code == 409, stale_retry.text
        assert "turno fallido o anulado" in stale_retry.json()["detail"]
        assert provider_state["calls"] == 2

        current = client.get(f"/api/sessions/{session_id}/state").json()
        assert current["state"]["time_label"].endswith("08:07")
        with database.connection() as conn:
            failed_user = conn.execute(
                "SELECT generation_status FROM messages "
                "WHERE session_id=? AND client_request_id=? AND role='user'",
                (session_id, first_payload["request_id"])
            ).fetchone()
        assert failed_user["generation_status"] == "failed"


def test_failed_turn_retry_rejected_if_snapshot_state_changed_without_later_turn(monkeypatch):
    with TestClient(app) as client:
        started, _entities = _create_state_ops_world(client)
        session_id = started["session_id"]
        provider_state = {"calls": 0}

        class FailThenSucceedProvider:
            name = "mock"

            async def generate(self, payload):
                provider_state["calls"] += 1
                if provider_state["calls"] == 1:
                    raise main_module.ProviderError("Fallo simulado del proveedor.")
                return NarratorResponse(
                    narration="El turno reintentado avanza cuatro minutos.",
                    elapsed_minutes=4
                )

        monkeypatch.setattr(
            main_module, "make_provider",
            lambda provider_name, settings: FailThenSucceedProvider()
        )
        payload = {
            "request_id": "ghost-snapshot-retry-001",
            "text": "Intento una acción que falla antes de responder",
            "provider": "mock"
        }
        failed = client.post(f"/api/sessions/{session_id}/turns", json=payload)
        assert failed.status_code == 502, failed.text
        assert client.get(f"/api/sessions/{session_id}/state").json()["state"]["time_label"].endswith("08:00")

        # Simulate a non-turn state mutation, such as approving a pending proposal
        # after the provider failed. No later user turn exists to trigger the chronology guard.
        with database.transaction() as conn:
            conn.execute(
                "UPDATE resources SET quantity=quantity-1 "
                "WHERE session_id=? AND resource_key='monedas'",
                (session_id,)
            )

        stale_retry = client.post(f"/api/sessions/{session_id}/turns", json=payload)
        assert stale_retry.status_code == 409, stale_retry.text
        assert "El estado de la partida cambió" in stale_retry.json()["detail"]
        assert provider_state["calls"] == 1

        current = client.get(f"/api/sessions/{session_id}/state").json()
        assert current["state"]["time_label"].endswith("08:00")
        assert next(
            resource for resource in current["resources"] if resource["resource_key"] == "monedas"
        )["quantity"] == 4


def test_undo_rejects_a_turn_that_is_not_the_latest_completed_turn(monkeypatch):
    with TestClient(app) as client:
        started, _entities = _create_state_ops_world(client)
        session_id = started["session_id"]
        provider_state = {"calls": 0}

        class QuietProvider:
            name = "mock"

            async def generate(self, payload):
                provider_state["calls"] += 1
                return NarratorResponse(
                    narration="La escena continúa sin un cambio de estado adicional.",
                    elapsed_minutes=1
                )

        monkeypatch.setattr(main_module, "make_provider", lambda provider_name, settings: QuietProvider())
        first = client.post(
            f"/api/sessions/{session_id}/turns",
            json={
                "request_id": "undo-order-first-001",
                "text": "Miro el claro del bosque",
                "provider": "mock",
                "visibility": "scene"
            }
        )
        assert first.status_code == 200, first.text
        second = client.post(
            f"/api/sessions/{session_id}/turns",
            json={
                "request_id": "undo-order-second-01",
                "text": "Escucho a los viajeros",
                "provider": "mock",
                "visibility": "scene"
            }
        )
        assert second.status_code == 200, second.text
        assert provider_state["calls"] == 2

        response = client.post(
            f"/api/sessions/{session_id}/turns/{first.json()['turn_id']}/undo",
            json={}
        )
        assert response.status_code == 409
        assert "turno completado más reciente" in response.json()["detail"]

        state = client.get(f"/api/sessions/{session_id}/state").json()
        assert state["state"]["time_label"].endswith("08:02")
        assert next(row for row in state["resources"] if row["resource_key"] == "monedas")["quantity"] == 5



def test_undo_completed_turn_is_not_blocked_by_a_later_failed_provider_request(monkeypatch):
    with TestClient(app) as client:
        started, _entities = _create_state_ops_world(client)
        session_id = started["session_id"]
        provider_state = {"calls": 0}

        class FailOnSecondCallProvider:
            name = "mock"

            async def generate(self, payload):
                provider_state["calls"] += 1
                if provider_state["calls"] == 2:
                    raise main_module.ProviderError("Fallo simulado del proveedor.")
                return NarratorResponse(
                    narration="La escena continúa.",
                    elapsed_minutes=2
                )

        monkeypatch.setattr(
            main_module, "make_provider",
            lambda provider_name, settings: FailOnSecondCallProvider()
        )
        first = client.post(
            f"/api/sessions/{session_id}/turns",
            json={
                "request_id": "undo-before-failed-001",
                "text": "Miro el claro del bosque",
                "provider": "mock"
            }
        )
        assert first.status_code == 200, first.text
        assert first.json()["state"]["state"]["time_label"].endswith("08:02")

        failed = client.post(
            f"/api/sessions/{session_id}/turns",
            json={
                "request_id": "provider-fails-after-turn-01",
                "text": "Pregunto qué ocurre",
                "provider": "mock"
            }
        )
        assert failed.status_code == 502
        assert "Fallo simulado del proveedor" in failed.json()["detail"]

        undone = client.post(
            f"/api/sessions/{session_id}/turns/{first.json()['turn_id']}/undo",
            json={}
        )
        assert undone.status_code == 200, undone.text
        assert undone.json()["undone"] is True
        assert undone.json()["state"]["state"]["time_label"].endswith("08:00")
        assert provider_state["calls"] == 2



def test_undo_restores_relationship_value_and_eco_use(monkeypatch):
    with TestClient(app) as client:
        started, entities = _create_state_ops_world(client)
        session_id = started["session_id"]
        protagonist_id = entities["Protagonista"]["id"]
        maelis_id = entities["Maelis Orven"]["id"]
        with database.transaction() as conn:
            conn.execute(
                "INSERT INTO relationships(id,session_id,from_entity_id,to_entity_id,axis,value,reason) "
                "VALUES(?,?,?,?,?,?,?)",
                (
                    uuid.uuid4().hex, session_id, protagonist_id, maelis_id,
                    "friendship", 50, "Valor base de prueba confirmado."
                )
            )
        provider_state = {"calls": 0}

        class EcoProvider:
            name = "mock"

            async def generate(self, payload):
                provider_state["calls"] += 1
                audience = list(payload["context"]["audience_ids"])
                return NarratorResponse(
                    narration="La tentativa de Eco queda registrada y Maelis reacciona al intento.",
                    elapsed_minutes=3,
                    events=[
                        EventProposal(
                            ref="undo-eco-source",
                            kind="power",
                            entity_id=maelis_id,
                            description="El protagonista intenta usar Eco sobre Maelis.",
                            witness_ids=audience
                        )
                    ],
                    state_changes=[
                        StateChangeProposal(
                            ref="undo-friendship-change",
                            entity_id=maelis_id,
                            field="friendship",
                            operation="delta",
                            numeric_value=-2,
                            text_value="",
                            reason="La interacción afecta temporalmente al vínculo.",
                            event_ref="undo-eco-source",
                            requires_approval=False
                        )
                    ],
                    power_uses=[
                        PowerUseProposal(
                            ability_key="eco",
                            target_entity_id=maelis_id,
                            event_ref="undo-eco-source",
                            result="Intento registrado para prueba de rollback.",
                            cost=1
                        )
                    ]
                )

        monkeypatch.setattr(main_module, "make_provider", lambda provider_name, settings: EcoProvider())
        response = client.post(
            f"/api/sessions/{session_id}/turns",
            json={
                "request_id": "undo-eco-relationship-001",
                "text": "/psiquico Uso Eco contra Maelis",
                "provider": "mock",
                "visibility": "scene"
            }
        )
        assert response.status_code == 200, response.text
        turn_id = response.json()["turn_id"]
        with database.connection() as conn:
            changed_rel = conn.execute(
                "SELECT value FROM relationships WHERE session_id=? AND from_entity_id=? AND to_entity_id=? AND axis='friendship'",
                (session_id, protagonist_id, maelis_id)
            ).fetchone()
            uses = conn.execute(
                "SELECT COUNT(*) AS n FROM ability_uses WHERE session_id=? AND target_entity_id=?",
                (session_id, maelis_id)
            ).fetchone()["n"]
        assert changed_rel["value"] == 48
        assert uses == 1

        undone = client.post(
            f"/api/sessions/{session_id}/turns/{turn_id}/undo",
            json={}
        )
        assert undone.status_code == 200, undone.text
        with database.connection() as conn:
            restored_rel = conn.execute(
                "SELECT value,reason FROM relationships WHERE session_id=? AND from_entity_id=? AND to_entity_id=? AND axis='friendship'",
                (session_id, protagonist_id, maelis_id)
            ).fetchone()
            restored_uses = conn.execute(
                "SELECT COUNT(*) AS n FROM ability_uses WHERE session_id=? AND target_entity_id=?",
                (session_id, maelis_id)
            ).fetchone()["n"]
        assert restored_rel["value"] == 50
        assert restored_rel["reason"] == "Valor base de prueba confirmado."
        assert restored_uses == 0
        assert undone.json()["state"]["state"]["time_label"].endswith("08:00")
        assert provider_state["calls"] == 1



def test_context_inspector_explains_private_messages_and_events_excluded_for_another_npc():
    with TestClient(app) as client:
        started = client.post(
            "/api/worlds/start",
            json={
                "name": "Prueba inspector privacidad " + uuid.uuid4().hex,
                "canon_text": "Las conversaciones privadas solo las conocen el protagonista y su destinatario.",
                "protagonist_name": "Protagonista",
                "session_name": "Inspector privado",
                "location": "Claro del bosque",
                "cast": [
                    {"name": "Maelis Orven", "kind": "character", "profile": "Maga curiosa."},
                    {"name": "Ivar Dalen", "kind": "character", "profile": "Lancero sarcástico."}
                ],
                "initial_inventory": []
            }
        )
        assert started.status_code == 200, started.text
        world_id, session_id = started.json()["world_id"], started.json()["session_id"]
        entities = client.get(f"/api/worlds/{world_id}/entities").json()
        by_name = {entity["name"]: entity for entity in entities}
        maelis_id = by_name["Maelis Orven"]["id"]
        ivar_id = by_name["Ivar Dalen"]["id"]

        private = client.post(
            f"/api/sessions/{session_id}/turns",
            json={
                "request_id": "context-private-maelis-001",
                "text": "Esto es confidencial: la llave está bajo la piedra azul.",
                "recipient_id": maelis_id,
                "provider": "mock",
                "visibility": "private"
            }
        )
        assert private.status_code == 200, private.text
        stored_messages = client.get(f"/api/sessions/{session_id}/messages").json()
        private_message = next(
            message for message in stored_messages
            if message["role"] == "user" and "confidencial" in message["content"]
        )

        preview = client.post(
            f"/api/sessions/{session_id}/context-preview",
            json={
                "text": "¿Qué sabe Ivar?",
                "recipient_id": ivar_id,
                "visibility": "scene"
            }
        )
        assert preview.status_code == 200, preview.text
        context = preview.json()["context"]
        diagnostics = preview.json()["diagnostics"]
        excluded_message = next(
            item for item in diagnostics["excluded_messages"]
            if item["message_id"] == private_message["id"]
        )
        assert "audiencia privada" in excluded_message["reason"]
        assert not any("la llave está bajo la piedra azul" in item["content"] for item in context["recent_messages"])

        excluded_private_events = [
            item for item in diagnostics["excluded_events"]
            if item["turn_id"] == private.json()["turn_id"]
        ]
        assert excluded_private_events
        assert any("audiencia privada" in item["reason"] for item in excluded_private_events)
        assert not any("confidencial" in item.get("description", "") for item in context["recent_events"])



def test_local_lorebook_budget_persists_and_changes_selection():
    with TestClient(app) as client:
        previous = client.get("/api/settings")
        assert previous.status_code == 200, previous.text
        previous_budget = previous.json()["lore_budget_chars"]
        started = client.post(
            "/api/worlds/start",
            json={
                "name": "Presupuesto Lorebook " + uuid.uuid4().hex,
                "canon_text": "Prueba de selección de fichas con presupuesto editable.",
                "protagonist_name": "Protagonista",
                "session_name": "Presupuesto",
                "location": "Claro del bosque",
                "cast": [
                    {"name": "Maelis Orven", "kind": "character", "profile": "Maga."}
                ],
                "initial_inventory": [],
                "initial_resources": []
            }
        )
        assert started.status_code == 200, started.text
        world_id, session_id = started.json()["world_id"], started.json()["session_id"]
        try:
            with database.transaction() as conn:
                for idx, (key, title, priority) in enumerate([
                    ("presupuesto-alpha", "Ficha Alpha", 1),
                    ("presupuesto-beta", "Ficha Beta", 2)
                ]):
                    conn.execute(
                        "INSERT INTO lore_entries(id,world_id,external_uid,title,keywords_json,content,priority,canon_status) "
                        "VALUES(?,?,?,?,?,?,?,?)",
                        (
                            uuid.uuid4().hex, world_id, f"test-budget-{idx}", title,
                            json.dumps([key]), "x" * 320, priority, "confirmed"
                        )
                    )

            saved = client.post("/api/settings", json={"lore_budget_chars": 500})
            assert saved.status_code == 200, saved.text
            assert saved.json()["lore_budget_chars"] == 500
            assert client.get("/api/settings").json()["lore_budget_chars"] == 500

            preview = client.post(
                f"/api/sessions/{session_id}/context-preview",
                json={
                    "text": "presupuesto-alpha y presupuesto-beta",
                    "visibility": "scene"
                }
            )
            assert preview.status_code == 200, preview.text
            context = preview.json()["context"]
            diagnostics = preview.json()["diagnostics"]
            selected_titles = [item["title"] for item in context["relevant_lore"]]
            assert selected_titles == ["Ficha Alpha"]
            assert diagnostics["lore_chars_budget"] == 500
            assert diagnostics["lore_chars_used"] <= 500
            omitted = {item["title"]: item["reason"] for item in diagnostics["omitted_lore_by_limit"]}
            assert omitted["Ficha Beta"] == "presupuesto de caracteres"

            invalid = client.post("/api/settings", json={"lore_budget_chars": 499})
            assert invalid.status_code == 422
        finally:
            restore = client.post(
                "/api/settings",
                json={"lore_budget_chars": previous_budget}
            )
            assert restore.status_code == 200, restore.text



def test_manual_prompt_contains_game_context_and_json_contract():
    with TestClient(app) as client:
        seed = client.post("/api/demo/seed", json={}).json()
        world_id = seed["world_id"]
        session_id = seed["session_id"]
        entities = client.get(f"/api/worlds/{world_id}/entities").json()
        maelis = next(entity for entity in entities if entity["name"] == "Maelis Orven")

        response = client.post(
            f"/api/sessions/{session_id}/manual-prompt",
            json={
                "text": "Le pregunto si conoce el camino.",
                "recipient_id": maelis["id"],
                "provider": "chatgpt_web",
                "visibility": "private"
            }
        )
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["provider"] == "chatgpt_web"
        assert "INPUT_JSON" in data["prompt"]
        assert "Le pregunto si conoce el camino." in data["prompt"]
        assert "Maelis Orven" in data["prompt"]
        assert '"narration"' in data["prompt"]
        assert "OPENAI_API_KEY" not in data["prompt"]
        assert len(data["context_hash"]) == 64


def test_manual_web_turn_accepts_pasted_json_without_api_call():
    with TestClient(app) as client:
        seed = client.post("/api/demo/seed", json={}).json()
        world_id = seed["world_id"]
        session_id = seed["session_id"]
        entities = client.get(f"/api/worlds/{world_id}/entities").json()
        maelis = next(entity for entity in entities if entity["name"] == "Maelis Orven")
        prepared = client.post(
            f"/api/sessions/{session_id}/manual-prompt",
            json={
                "text": "Le pregunto por la senda.",
                "recipient_id": maelis["id"],
                "provider": "chatgpt_web",
                "visibility": "private"
            }
        )
        assert prepared.status_code == 200, prepared.text
        context_hash = prepared.json()["context_hash"]
        pasted = json.dumps({
            "narration": "Maelis observa la senda y responde que no está segura.",
            "events": [],
            "state_changes": [],
            "elapsed_minutes": 1,
            "movements": [],
            "inventory_ops": [],
            "resource_ops": [],
            "power_uses": [],
            "pending": []
        }, ensure_ascii=False)

        response = client.post(
            f"/api/sessions/{session_id}/turns",
            json={
                "request_id": "manual-web-turn-0001",
                "text": "Le pregunto por la senda.",
                "recipient_id": maelis["id"],
                "provider": "chatgpt_web",
                "visibility": "private",
                "external_response": pasted,
                "manual_context_hash": context_hash
            }
        )
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["narration"].startswith("Maelis observa la senda")
        messages = client.get(f"/api/sessions/{session_id}/messages").json()
        assistant = next(message for message in messages if message["role"] == "assistant" and message["content"] == "Maelis observa la senda y responde que no está segura.")
        assert assistant["provider"] == "chatgpt_web"
        assert assistant["generation_status"] == "complete"


def test_manual_web_turn_rejects_non_json_response():
    with TestClient(app) as client:
        seed = client.post("/api/demo/seed", json={}).json()
        session_id = seed["session_id"]
        prepared = client.post(
            f"/api/sessions/{session_id}/manual-prompt",
            json={
                "text": "Observo alrededor.",
                "provider": "gemini_web",
                "visibility": "scene"
            }
        )
        assert prepared.status_code == 200, prepared.text
        response = client.post(
            f"/api/sessions/{session_id}/turns",
            json={
                "request_id": "manual-web-invalid-0001",
                "text": "Observo alrededor.",
                "provider": "gemini_web",
                "external_response": "La respuesta es que ves una torre.",
                "manual_context_hash": prepared.json()["context_hash"]
            }
        )
        assert response.status_code == 502
        assert "JSON válido" in response.json()["detail"]
        messages = client.get(f"/api/sessions/{session_id}/messages").json()
        failed_user = next(message for message in messages if message["role"] == "user" and message["content"] == "Observo alrededor.")
        assert failed_user["generation_status"] == "failed"
        assert not any(message["role"] == "assistant" and message["turn_id"] == failed_user["turn_id"] for message in messages)



def test_manual_web_turn_rejects_stale_prepared_context():
    with TestClient(app) as client:
        seed = client.post("/api/demo/seed", json={}).json()
        session_id = seed["session_id"]
        prepared = client.post(
            f"/api/sessions/{session_id}/manual-prompt",
            json={
                "text": "Observo alrededor con atención.",
                "provider": "chatgpt_web",
                "visibility": "scene"
            }
        )
        assert prepared.status_code == 200, prepared.text
        old_hash = prepared.json()["context_hash"]

        changed = client.post(
            f"/api/sessions/{session_id}/turns",
            json={
                "request_id": "change-state-before-manual-001",
                "text": "Observo la torre y describo su color.",
                "provider": "mock",
                "visibility": "scene"
            }
        )
        assert changed.status_code == 200, changed.text

        response = client.post(
            f"/api/sessions/{session_id}/turns",
            json={
                "request_id": "manual-stale-context-0001",
                "text": "Observo alrededor con atención.",
                "provider": "chatgpt_web",
                "visibility": "scene",
                "external_response": json.dumps({
                    "narration": "La torre parece cercana.",
                    "events": [],
                    "state_changes": [],
                    "elapsed_minutes": 1,
                    "movements": [],
                    "inventory_ops": [],
                    "resource_ops": [],
                    "power_uses": [],
                    "pending": []
                }),
                "manual_context_hash": old_hash
            }
        )
        assert response.status_code == 409
        assert "La partida cambió" in response.json()["detail"]
        messages = client.get(f"/api/sessions/{session_id}/messages").json()
        assert not any(m["role"] == "user" and m["content"] == "Observo alrededor con atención." for m in messages)


def test_manual_web_turn_can_retry_truncated_json_with_same_request_id():
    """A truncated pasted response must preserve game state and allow one clean retry."""
    with TestClient(app) as client:
        seed = client.post("/api/demo/seed", json={}).json()
        session_id = seed["session_id"]
        prepared = client.post(
            f"/api/sessions/{session_id}/manual-prompt",
            json={
                "text": "Observo el camino con cuidado.",
                "provider": "chatgpt_web",
                "visibility": "scene"
            }
        )
        assert prepared.status_code == 200, prepared.text
        initial_game_state = client.get(f"/api/sessions/{session_id}/state").json()["state"]
        with database.connection() as conn:
            initial_counts = {
                table: conn.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE session_id=?", (session_id,)
                ).fetchone()[0]
                for table in ("events", "state_changes", "inventory_items", "resources", "ability_uses")
            }
        common = {
            "request_id": "manual-web-truncated-retry-001",
            "text": "Observo el camino con cuidado.",
            "provider": "chatgpt_web",
            "visibility": "scene",
            "manual_context_hash": prepared.json()["context_hash"]
        }

        truncated = client.post(
            f"/api/sessions/{session_id}/turns",
            json={
                **common,
                "external_response": '{"narration":"El camino se abre hacia un arroyo'
            }
        )
        assert truncated.status_code == 502
        assert "JSON válido" in truncated.json()["detail"]
        assert client.get(f"/api/sessions/{session_id}/state").json()["state"] == initial_game_state
        messages_after_failure = client.get(f"/api/sessions/{session_id}/messages").json()
        failed_user = next(
            message for message in messages_after_failure
            if message["role"] == "user" and message["content"] == common["text"]
        )
        assert failed_user["generation_status"] == "failed"
        assert not any(
            message["role"] == "assistant" and message["turn_id"] == failed_user["turn_id"]
            for message in messages_after_failure
        )
        with database.connection() as conn:
            for table in ("events", "state_changes", "inventory_items", "resources", "ability_uses"):
                count = conn.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE session_id=?", (session_id,)
                ).fetchone()[0]
                # The malformed JSON must not create any game-state rows.
                assert count == initial_counts[table]

        corrected_json = json.dumps({
            "narration": "El camino desciende hacia un arroyo poco profundo.",
            "events": [],
            "state_changes": [],
            "elapsed_minutes": 1,
            "movements": [],
            "inventory_ops": [],
            "resource_ops": [],
            "power_uses": [],
            "pending": []
        }, ensure_ascii=False)
        recovered = client.post(
            f"/api/sessions/{session_id}/turns",
            json={**common, "external_response": corrected_json}
        )
        assert recovered.status_code == 200, recovered.text
        assert "arroyo poco profundo" in recovered.json()["narration"]

        messages_after_retry = client.get(f"/api/sessions/{session_id}/messages").json()
        user_messages = [
            message for message in messages_after_retry
            if message["role"] == "user" and message["content"] == common["text"]
        ]
        assistant_messages = [
            message for message in messages_after_retry
            if message["role"] == "assistant" and "arroyo poco profundo" in message["content"]
        ]
        assert len(user_messages) == 1
        assert user_messages[0]["generation_status"] == "complete"
        assert len(assistant_messages) == 1


def test_manual_web_mode_allows_multiple_consecutive_turns_without_api_calls():
    """Several copy/paste exchanges should work in one session without a local call quota."""
    with TestClient(app) as client:
        seed = client.post("/api/demo/seed", json={}).json()
        session_id = seed["session_id"]
        actions = [
            "Observo el camino.",
            "Me acerco al arroyo.",
            "Escucho si hay alguien cerca."
        ]

        for index, action in enumerate(actions, start=1):
            prepared = client.post(
                f"/api/sessions/{session_id}/manual-prompt",
                json={
                    "text": action,
                    "provider": "gemini_web",
                    "visibility": "scene"
                }
            )
            assert prepared.status_code == 200, prepared.text
            pasted_json = json.dumps({
                "narration": f"Respuesta manual número {index}.",
                "events": [],
                "state_changes": [],
                "elapsed_minutes": 1,
                "movements": [],
                "inventory_ops": [],
                "resource_ops": [],
                "power_uses": [],
                "pending": []
            }, ensure_ascii=False)
            response = client.post(
                f"/api/sessions/{session_id}/turns",
                json={
                    "request_id": f"manual-web-multi-{index:04d}",
                    "text": action,
                    "provider": "gemini_web",
                    "visibility": "scene",
                    "external_response": pasted_json,
                    "manual_context_hash": prepared.json()["context_hash"]
                }
            )
            assert response.status_code == 200, response.text
            assert response.json()["narration"] == f"Respuesta manual número {index}."

        messages = client.get(f"/api/sessions/{session_id}/messages").json()
        accepted = [
            message for message in messages
            if message["role"] == "assistant"
            and message["provider"] == "gemini_web"
            and message["generation_status"] == "complete"
            and message["content"].startswith("Respuesta manual número")
        ]
        assert len(accepted) == 3



def test_local_commands_work_without_creating_narrative_turns():
    with TestClient(app) as client:
        seed = client.post("/api/demo/seed", json={}).json()
        session_id = seed["session_id"]
        before = client.get(f"/api/sessions/{session_id}/messages").json()

        state = client.post(
            f"/api/sessions/{session_id}/commands", json={"text": "/estado"}
        )
        inventory = client.post(
            f"/api/sessions/{session_id}/commands", json={"text": "/inventario"}
        )
        help_response = client.post(
            f"/api/sessions/{session_id}/commands", json={"text": "/ayuda"}
        )
        backup = client.post(
            f"/api/sessions/{session_id}/commands", json={"text": "/guardar"}
        )

        assert state.status_code == 200 and state.json()["command"] == "estado"
        assert state.json()["state"]["state"]["time_label"] == client.get(f"/api/sessions/{session_id}/state").json()["state"]["time_label"]
        assert inventory.status_code == 200 and inventory.json()["command"] == "inventario"
        assert "/salto" in " ".join(help_response.json()["help"])
        assert backup.status_code == 200 and Path(backup.json()["path"]).exists()
        after = client.get(f"/api/sessions/{session_id}/messages").json()
        assert len(after) == len(before)


def test_typo_of_reserved_local_command_is_rejected_without_creating_a_turn():
    with TestClient(app) as client:
        seed = client.post("/api/demo/seed", json={}).json()
        session_id = seed["session_id"]
        before = client.get(f"/api/sessions/{session_id}/messages").json()
        response = client.post(
            f"/api/sessions/{session_id}/turns",
            json={"request_id": "unknown-command-001", "text": "/estdao", "provider": "mock"}
        )
        assert response.status_code == 422
        assert "error tipográfico" in response.json()["detail"]
        after = client.get(f"/api/sessions/{session_id}/messages").json()
        assert after == before


def test_skip_command_accepts_days_and_rejects_malformed_units():
    assert main_module.parse_skip("/salto 1 día") == {"minutes": 1440, "destination": ""}
    assert main_module.parse_skip("/salto 2 dias -> Aldea") == {"minutes": 2880, "destination": "Aldea"}
    assert main_module.parse_skip("/salto 30 minutos") == {"minutes": 30, "destination": ""}
    from fastapi import HTTPException
    import pytest

    with pytest.raises(HTTPException) as error:
        main_module.parse_skip("/salto 1 semana")
    assert error.value.status_code == 422
    assert "Formato de salto incorrecto" in error.value.detail


def test_context_recovers_relevant_old_event_beyond_the_recent_window():
    with TestClient(app) as client:
        seed = client.post("/api/demo/seed", json={}).json()
        session_id = seed["session_id"]
        with database.transaction() as conn:
            session = session_row(conn, session_id)
            protagonist_id = session["protagonist_entity_id"]
            conn.execute(
                "INSERT INTO events(id,session_id,turn_id,external_ref,kind,entity_id,description,witnesses_json,status,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (uuid.uuid4().hex, session_id, "old-relevant-turn", "old-medallion", "object", protagonist_id,
                 "El medallón de obsidiana quedó enterrado bajo la torre del norte.", json.dumps([protagonist_id]), "recorded", "2020-01-01 00:00:00")
            )
            for index in range(18):
                conn.execute(
                    "INSERT INTO events(id,session_id,turn_id,external_ref,kind,entity_id,description,witnesses_json,status,created_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (uuid.uuid4().hex, session_id, f"noise-turn-{index}", f"noise-{index}", "observation", protagonist_id,
                     f"Un detalle cotidiano irrelevante número {index} ocurrió en la plaza.", json.dumps([protagonist_id]), "recorded",
                     f"2026-10-{(index % 20) + 1:02d} 12:00:00")
                )
            context = build_context(
                conn, session, "Busco el medallón de obsidiana.", "", uuid.uuid4().hex,
                visibility="scene", include_diagnostics=True
            )
        descriptions = [event["description"] for event in context["recent_events"]]
        assert any("medallón de obsidiana" in description for description in descriptions)
        diagnostics = context["_diagnostics"]
        assert diagnostics["events_recovered_by_relevance"] >= 1


def test_context_fails_closed_when_old_message_audience_metadata_is_corrupt():
    with TestClient(app) as client:
        seed = client.post("/api/demo/seed", json={}).json()
        session_id = seed["session_id"]
        world_id = seed["world_id"]
        entities = client.get(f"/api/worlds/{world_id}/entities").json()
        maelis = next(entity for entity in entities if entity["name"] == "Maelis Orven")
        with database.transaction() as conn:
            conn.execute(
                "INSERT INTO messages(id,session_id,turn_id,client_request_id,turn_index,role,recipient_entity_id,content,provider,generation_status,metadata_json) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (uuid.uuid4().hex, session_id, "corrupt-private-turn", "corrupt-private-001", 99,
                 "user", maelis["id"], "El secreto es la llave azul.", "mock", "complete", "not-json")
            )
            session = session_row(conn, session_id)
            context = build_context(
                conn, session, "Pregunto por la llave azul.", maelis["id"], uuid.uuid4().hex,
                visibility="private", audience_ids=[session["protagonist_entity_id"], maelis["id"]],
                include_diagnostics=True
            )
        assert all("secreto es la llave azul" not in message["content"] for message in context["recent_messages"])
        assert any("metadatos dañados" in item["reason"] for item in context["_diagnostics"]["excluded_messages"])



def test_new_turn_is_rejected_while_another_turn_is_processing():
    with TestClient(app) as client:
        seed = client.post("/api/demo/seed", json={}).json()
        session_id = seed["session_id"]
        with database.transaction() as conn:
            conn.execute(
                "INSERT INTO messages(id,session_id,turn_id,client_request_id,turn_index,role,recipient_entity_id,content,provider,generation_status,metadata_json) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (uuid.uuid4().hex, session_id, "active-turn-test", "active-turn-request-001",
                 999, "user", "", "Observa la puerta.", "mock", "processing",
                 json.dumps({
                     "visibility": "scene",
                     "audience_ids": [],
                     "processing_owner_pid": os.getpid(),
                     "processing_owner_start_token": main_module._process_start_token(os.getpid())
                 }))
            )
        before = client.get(f"/api/sessions/{session_id}/messages").json()
        response = client.post(
            f"/api/sessions/{session_id}/turns",
            json={"request_id":"overlap-turn-request-001","text":"Sigo por el camino.","provider":"mock"}
        )
        assert response.status_code == 409
        assert "otro turno en curso" in response.json()["detail"]
        assert client.get(f"/api/sessions/{session_id}/messages").json() == before



def test_submit_turn_recovers_owner_that_dies_after_startup_recovery(monkeypatch):
    with TestClient(app) as client:
        seed = client.post("/api/demo/seed", json={}).json()
        session_id = seed["session_id"]
        owner_pid = 515151
        turn_id = "late-death-" + uuid.uuid4().hex
        request_id = "late-death-request-" + uuid.uuid4().hex[:12]
        with database.transaction() as conn:
            next_index = int(conn.execute(
                "SELECT COALESCE(MAX(turn_index),0)+1 AS n FROM messages WHERE session_id=?",
                (session_id,)
            ).fetchone()["n"])
            conn.execute(
                "INSERT INTO messages(id,session_id,turn_id,client_request_id,turn_index,role,"
                "recipient_entity_id,content,provider,generation_status,metadata_json) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    uuid.uuid4().hex, session_id, turn_id, request_id, next_index, "user", "",
                    "Turno cuyo propietario muere tras el arranque", "mock", "processing",
                    json.dumps({
                        "visibility": "scene",
                        "audience_ids": [],
                        "processing_owner_pid": owner_pid,
                        "processing_owner_start_token": "old-process-instance"
                    })
                )
            )
            main_module.create_turn_snapshot(conn, session_id, turn_id, next_index)

        # Startup sees the original owner alive, so it correctly preserves the marker.
        monkeypatch.setattr(
            main_module, "_process_is_alive",
            lambda pid, expected_start_token=None: pid == owner_pid
        )
        assert main_module.recover_interrupted_turns() == 0

        # The owner then dies. The request-time recovery must detect this before
        # querying the existing request/active-turn markers.
        monkeypatch.setattr(
            main_module, "_process_is_alive",
            lambda pid, expected_start_token=None: False
        )
        response = client.post(
            f"/api/sessions/{session_id}/turns",
            json={
                "request_id": "new-request-after-owner-death-001",
                "text": "Sigo después de recuperar el turno huérfano.",
                "provider": "mock"
            }
        )
        assert response.status_code == 200, response.text
        with database.connection() as conn:
            old_marker = conn.execute(
                "SELECT generation_status,metadata_json FROM messages WHERE turn_id=?",
                (turn_id,)
            ).fetchone()
        assert old_marker["generation_status"] == "failed"
        old_metadata = json.loads(old_marker["metadata_json"])
        assert old_metadata["recovered_during_runtime"] is True
        assert "recovered_after_restart" not in old_metadata
        assert "processing_owner_pid" not in old_metadata
        assert "processing_owner_start_token" not in old_metadata


def test_process_identity_detects_pid_reuse_when_start_token_changes(monkeypatch):
    current_pid = os.getpid()
    monkeypatch.setattr(main_module, "_process_start_token", lambda pid: "new-process-instance")
    assert main_module._process_is_alive(current_pid, "old-process-instance") is False
    assert main_module._process_is_alive(current_pid, "new-process-instance") is True

def test_backup_rejects_in_flight_turn_and_keeps_no_partial_file():
    with TestClient(app) as client:
        seed = client.post("/api/demo/seed", json={}).json()
        session_id = seed["session_id"]
        with database.transaction() as conn:
            conn.execute(
                "INSERT INTO messages(id,session_id,turn_id,client_request_id,turn_index,role,recipient_entity_id,content,provider,generation_status,metadata_json) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (uuid.uuid4().hex, session_id, "active-backup-test", "active-backup-request-001",
                 999, "user", "", "Observa la puerta.", "mock", "processing",
                 json.dumps({"visibility":"scene","audience_ids":[]}))
            )
        response = client.post(f"/api/sessions/{session_id}/backup")
        assert response.status_code == 409
        assert "turno en curso" in response.json()["detail"]
        backup_dir = database.path.parent / "backups"
        assert not list(backup_dir.glob(f"backup-{session_id}-*.sqlite3")) if backup_dir.exists() else True


def test_backup_is_a_complete_readable_sqlite_database():
    import sqlite3

    with TestClient(app) as client:
        seed = client.post("/api/demo/seed", json={}).json()
        session_id = seed["session_id"]
        response = client.post(f"/api/sessions/{session_id}/backup")
        assert response.status_code == 200, response.text
        backup_path = Path(response.json()["path"])
        assert backup_path.exists()
        assert not backup_path.with_name(backup_path.name + ".tmp").exists()
        with sqlite3.connect(str(backup_path)) as conn:
            assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert conn.execute("SELECT 1 FROM sessions WHERE id=?", (session_id,)).fetchone() is not None



def test_multi_day_skip_updates_clock_and_location_without_applying_model_side_effects():
    with TestClient(app) as client:
        seed = client.post("/api/demo/seed", json={}).json()
        session_id = seed["session_id"]
        before_state = client.get(f"/api/sessions/{session_id}/state").json()
        before_inventory = before_state["inventory"]
        with database.connection() as conn:
            session = session_row(conn, session_id)
            protagonist_id = session["protagonist_entity_id"]
            before_events = [dict(row) for row in conn.execute(
                "SELECT id,turn_id,external_ref,kind,entity_id,description,status "
                "FROM events WHERE session_id=? ORDER BY id", (session_id,)
            ).fetchall()]
        prompt = client.post(
            f"/api/sessions/{session_id}/manual-prompt",
            json={
                "text": "/salto 2 días -> Aldea",
                "provider": "chatgpt_web",
                "visibility": "scene"
            }
        )
        assert prompt.status_code == 200, prompt.text

        external = json.dumps({
            "narration": "Transcurren dos días y llegas a la Aldea indicada.",
            "events": [{
                "ref": "e1", "kind": "object", "entity_id": protagonist_id,
                "description": "Encuentra una espada legendaria durante el viaje.",
                "witness_ids": [protagonist_id]
            }],
            "state_changes": [{
                "ref": "c1", "entity_id": protagonist_id, "field": "friendship",
                "operation": "delta", "numeric_value": 3, "text_value": "",
                "reason": "La amistad aumentó durante el viaje.", "event_ref": "e1",
                "requires_approval": False
            }],
            "elapsed_minutes": 2880,
            "movements": [{
                "entity_id": protagonist_id, "destination": "Torre",
                "reason": "Viaja a otra ubicación.", "event_ref": "e1"
            }],
            "inventory_ops": [{
                "operation": "acquire", "item_name": "Espada legendaria",
                "quantity": 1, "condition": "normal",
                "carrier_entity_id": protagonist_id, "location": "Aldea",
                "reason": "Hallazgo durante el salto.", "event_ref": "e1",
                "cost": 0, "currency_key": "monedas"
            }],
            "resource_ops": [],
            "power_uses": [],
            "pending": []
        }, ensure_ascii=False)
        response = client.post(
            f"/api/sessions/{session_id}/turns",
            json={
                "request_id": "manual-day-skip-test-001",
                "text": "/salto 2 días -> Aldea",
                "provider": "chatgpt_web",
                "visibility": "scene",
                "external_response": external,
                "manual_context_hash": prompt.json()["context_hash"]
            }
        )
        assert response.status_code == 200, response.text
        after_state = client.get(f"/api/sessions/{session_id}/state").json()

        assert after_state["state"]["day"] == before_state["state"]["day"] + 2
        assert after_state["state"]["minute_of_day"] == before_state["state"]["minute_of_day"]
        assert after_state["state"]["location"] == "Aldea"
        assert after_state["inventory"] == before_inventory
        with database.connection() as conn:
            after_events = [dict(row) for row in conn.execute(
                "SELECT id,turn_id,external_ref,kind,entity_id,description,status "
                "FROM events WHERE session_id=? ORDER BY id", (session_id,)
            ).fetchall()]
        assert after_events == before_events
        assert any("no aplicó" in note for note in response.json()["pending_notes"])

        with database.connection() as conn:
            presence = conn.execute(
                "SELECT location,presence_status FROM session_presence WHERE session_id=? AND entity_id=?",
                (session_id, protagonist_id)
            ).fetchone()
        assert presence["location"] == "Aldea"
        assert presence["presence_status"] == "present"


def test_duplicate_state_change_refs_are_quarantined_and_do_not_block_the_session():
    with TestClient(app) as client:
        seed = client.post("/api/demo/seed", json={}).json()
        world_id, session_id = seed["world_id"], seed["session_id"]
        entities = client.get(f"/api/worlds/{world_id}/entities").json()
        protagonist = next(entity for entity in entities if entity["kind"] == "protagonist")
        maelis = next(entity for entity in entities if entity["name"] == "Maelis Orven")
        text = "Le pregunto a Maelis cómo se encuentra."
        prepared = client.post(
            f"/api/sessions/{session_id}/manual-prompt",
            json={
                "text": text, "recipient_id": maelis["id"],
                "provider": "chatgpt_web", "visibility": "private"
            }
        )
        assert prepared.status_code == 200, prepared.text
        duplicate_change = {
            "ref": "change-duplicate-1",
            "entity_id": maelis["id"],
            "field": "friendship",
            "operation": "delta",
            "numeric_value": 2,
            "text_value": "",
            "reason": "Maelis responde de manera cordial.",
            "event_ref": "event-dialogue-1",
            "requires_approval": False
        }
        external = json.dumps({
            "narration": "Maelis te escucha y responde con cautela.",
            "events": [{
                "ref": "event-dialogue-1", "kind": "dialogue",
                "entity_id": maelis["id"],
                "description": "Maelis escucha la pregunta del protagonista.",
                "witness_ids": [protagonist["id"], maelis["id"]]
            }],
            "state_changes": [duplicate_change, {**duplicate_change, "numeric_value": 3}],
            "elapsed_minutes": 1,
            "movements": [], "inventory_ops": [], "resource_ops": [],
            "power_uses": [], "pending": []
        }, ensure_ascii=False)
        request = {
            "request_id": "duplicate-state-ref-0001",
            "text": text, "recipient_id": maelis["id"],
            "provider": "chatgpt_web", "visibility": "private",
            "external_response": external,
            "manual_context_hash": prepared.json()["context_hash"]
        }
        response = client.post(f"/api/sessions/{session_id}/turns", json=request)
        assert response.status_code == 200, response.text
        assert any("se repite en la respuesta" in note for note in response.json()["pending_notes"])

        changes = client.get(f"/api/sessions/{session_id}/state").json()["pending_changes"]
        duplicate_audits = [change for change in changes if change["field"] == "friendship"]
        assert len(duplicate_audits) == 1
        assert "referencia" in duplicate_audits[0]["reason"].lower()

        # The invalid proposal must not leave a stale processing row that locks the session.
        follow_up = client.post(
            f"/api/sessions/{session_id}/turns",
            json={
                "request_id": "after-duplicate-ref-0001",
                "text": "Observo el camino.",
                "provider": "mock",
                "visibility": "scene"
            }
        )
        assert follow_up.status_code == 200, follow_up.text


def test_duplicate_inventory_and_resource_operations_never_apply_twice():
    with TestClient(app) as client:
        seed = client.post("/api/demo/seed", json={}).json()
        world_id, session_id = seed["world_id"], seed["session_id"]
        entities = client.get(f"/api/worlds/{world_id}/entities").json()
        protagonist = next(entity for entity in entities if entity["kind"] == "protagonist")
        text = "Recibo una recompensa y encuentro pan en una cesta."
        prepared = client.post(
            f"/api/sessions/{session_id}/manual-prompt",
            json={"text": text, "provider": "gemini_web", "visibility": "scene"}
        )
        assert prepared.status_code == 200, prepared.text
        duplicate_resource = {
            "operation": "gain", "resource_key": "monedas",
            "display_name": "Monedas", "quantity": 5, "unit": "monedas",
            "reason": "Recompensa recibida.", "event_ref": "resource-event-1"
        }
        duplicate_item = {
            "operation": "acquire", "item_name": "pan", "quantity": 2,
            "condition": "normal", "carrier_entity_id": protagonist["id"],
            "location": "Claro en el Bosque de las Bestias",
            "reason": "Hallazgo recogido.", "event_ref": "object-event-1",
            "cost": 0, "currency_key": "monedas"
        }
        external = json.dumps({
            "narration": "Encuentras pan en una cesta y alguien anuncia una recompensa.",
            "events": [
                {
                    "ref": "resource-event-1", "kind": "resource",
                    "entity_id": protagonist["id"],
                    "description": "El protagonista recibe monedas como recompensa.",
                    "witness_ids": [protagonist["id"]]
                },
                {
                    "ref": "object-event-1", "kind": "object",
                    "entity_id": protagonist["id"],
                    "description": "El protagonista encuentra pan en una cesta.",
                    "witness_ids": [protagonist["id"]]
                }
            ],
            "state_changes": [], "elapsed_minutes": 1, "movements": [],
            "inventory_ops": [duplicate_item, duplicate_item],
            "resource_ops": [duplicate_resource, duplicate_resource],
            "power_uses": [], "pending": []
        }, ensure_ascii=False)
        response = client.post(
            f"/api/sessions/{session_id}/turns",
            json={
                "request_id": "duplicate-operations-0001",
                "text": text, "provider": "gemini_web", "visibility": "scene",
                "external_response": external,
                "manual_context_hash": prepared.json()["context_hash"]
            }
        )
        assert response.status_code == 200, response.text
        state = client.get(f"/api/sessions/{session_id}/state").json()
        assert not any(item["display_name"].casefold() == "pan" for item in state["inventory"])
        assert not any(resource["resource_key"] == "monedas" for resource in state["resources"])
        assert any("Inventario: acquire pan" in note and "varias veces" in note for note in response.json()["pending_notes"])
        assert any("Recurso: gain Monedas" in note and "varias veces" in note for note in response.json()["pending_notes"])


def test_unexpected_state_application_failure_marks_turn_failed_and_allows_same_request_retry(monkeypatch):
    with TestClient(app) as client:
        seed = client.post("/api/demo/seed", json={}).json()
        session_id = seed["session_id"]
        payload = {
            "request_id": "apply-failure-recovery-001",
            "text": "Observo el sendero.",
            "provider": "mock",
            "visibility": "scene"
        }
        original_apply = main_module.apply_narrator_result

        def fail_once(*args, **kwargs):
            raise RuntimeError("injected test failure during atomic application")

        monkeypatch.setattr(main_module, "apply_narrator_result", fail_once)
        failed = client.post(f"/api/sessions/{session_id}/turns", json=payload)
        assert failed.status_code == 502
        assert "No se aplicaron cambios" in failed.json()["detail"]

        messages = client.get(f"/api/sessions/{session_id}/messages").json()
        failed_user = next(
            message for message in messages
            if message["role"] == "user" and message["content"] == payload["text"]
        )
        assert failed_user["generation_status"] == "failed"

        monkeypatch.setattr(main_module, "apply_narrator_result", original_apply)
        recovered = client.post(f"/api/sessions/{session_id}/turns", json=payload)
        assert recovered.status_code == 200, recovered.text
        assert recovered.json()["turn_id"] == failed_user["turn_id"]

        messages_after = client.get(f"/api/sessions/{session_id}/messages").json()
        assert len([m for m in messages_after if m["role"] == "user" and m["content"] == payload["text"]]) == 1
        assert len([m for m in messages_after if m["role"] == "assistant" and m["turn_id"] == failed_user["turn_id"]]) == 1


def test_history_retrieval_matches_common_spanish_plural_and_verb_forms():
    old_fact = relevance_terms("Las llaves antiguas quedaron junto al cofre; recogí una bolsa.")
    current_action = relevance_terms("Busco la llave antigua y quiero recoger la bolsa.")
    assert {"llave", "antigua", "recog"}.issubset(old_fact & current_action)


def test_100_short_turns_persist_and_restore_exact_state_after_database_reinitialization():
    import sqlite3

    with TestClient(app) as client:
        seed = client.post("/api/demo/seed", json={}).json()
        session_id = seed["session_id"]
        short_actions = ["Sí.", "No.", "Sigo.", "Miro alrededor.", "Escucho con atención."]

        for index in range(100):
            response = client.post(
                f"/api/sessions/{session_id}/turns",
                json={
                    "request_id": f"campaign-100-{index:03d}-request",
                    "text": short_actions[index % len(short_actions)],
                    "provider": "mock",
                    "visibility": "scene"
                }
            )
            assert response.status_code == 200, f"Turno {index + 1}: {response.text}"

        before_state = client.get(f"/api/sessions/{session_id}/state").json()
        before_messages = client.get(f"/api/sessions/{session_id}/messages").json()
        assert len(before_messages) == 200
        assert len([message for message in before_messages if message["role"] == "user"]) == 100
        assert len([
            message for message in before_messages
            if message["role"] == "assistant" and message["generation_status"] == "complete"
        ]) == 100
        assert before_state["state"]["minute_of_day"] == 580

        with database.connection() as conn:
            event_count = conn.execute(
                "SELECT COUNT(*) FROM events WHERE session_id=?", (session_id,)
            ).fetchone()[0]
            before_tables = {
                table: [
                    dict(row) for row in conn.execute(
                        f"SELECT * FROM {table} WHERE session_id=? ORDER BY rowid", (session_id,)
                    ).fetchall()
                ]
                for table in main_module.RESTORE_SESSION_TABLES
            }
        assert event_count == 100

        # Reinitialization simulates application restart; no state may live only in process memory.
        database.initialize()
        assert client.get(f"/api/sessions/{session_id}/state").json() == before_state
        assert client.get(f"/api/sessions/{session_id}/messages").json() == before_messages

        backup = client.post(f"/api/sessions/{session_id}/backup", json={})
        assert backup.status_code == 200, backup.text
        backup_data = backup.json()
        backup_name = backup_data["backup_name"]
        with sqlite3.connect(backup_data["path"]) as conn:
            assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert conn.execute(
                "SELECT COUNT(*) FROM messages WHERE session_id=?", (session_id,)
            ).fetchone()[0] == 200
            assert conn.execute(
                "SELECT COUNT(*) FROM events WHERE session_id=?", (session_id,)
            ).fetchone()[0] == 100

        # Introduce one real post-backup mutation so restore must undo it.
        later_turn = client.post(
            f"/api/sessions/{session_id}/turns",
            json={
                "request_id": "campaign-100-post-backup-mutation",
                "text": "Sigo.",
                "provider": "mock",
                "visibility": "scene"
            }
        )
        assert later_turn.status_code == 200, later_turn.text
        assert client.get(f"/api/sessions/{session_id}/messages").json() != before_messages

        restored = client.post(
            f"/api/sessions/{session_id}/restore",
            json={"backup_name": backup_name, "confirmation": "RESTAURAR"}
        )
        assert restored.status_code == 200, restored.text
        assert client.get(f"/api/sessions/{session_id}/state").json() == before_state
        assert client.get(f"/api/sessions/{session_id}/messages").json() == before_messages
        with database.connection() as conn:
            restored_tables = {
                table: [
                    dict(row) for row in conn.execute(
                        f"SELECT * FROM {table} WHERE session_id=? ORDER BY rowid", (session_id,)
                    ).fetchall()
                ]
                for table in main_module.RESTORE_SESSION_TABLES
            }
        assert restored_tables == before_tables



def test_mixed_50_turn_continuity_campaign_with_retries_privacy_and_restore(monkeypatch):
    """Deterministic mixed campaign; real ChatGPT/Gemini web remains a separate manual trial."""
    import sqlite3

    with TestClient(app) as client:
        started, entities = _create_state_ops_world(client)
        session_id = started["session_id"]
        protagonist_id = entities["Protagonista"]["id"]
        maelis_id = entities["Maelis Orven"]["id"]
        ivar_id = entities["Ivar Dalen"]["id"]
        secret = "SECRETO-CAMPANA-09"

        # Give the deterministic campaign enough currency to exercise several paid buys.
        with database.transaction() as conn:
            conn.execute(
                "UPDATE resources SET quantity=100 WHERE session_id=? AND resource_key='monedas'",
                (session_id,)
            )

        class CampaignProvider:
            name = "mock"

            async def generate(self, payload):
                text = payload["user_message"]
                audience = list(payload["context"]["audience_ids"])
                match = re.search(r"CAMPAIGN (\d+)", text)
                index = int(match.group(1)) if match else 0
                if "Compro una manzana" in text:
                    ref = f"campaign-purchase-{index}"
                    return NarratorResponse(
                        narration=f"Compra registrada en el turno {index}.",
                        events=[EventProposal(
                            ref=ref, kind="object", entity_id=protagonist_id,
                            description="El protagonista compra una manzana por dos monedas y la recibe.",
                            witness_ids=audience
                        )],
                        inventory_ops=[InventoryOperation(
                            operation="acquire", item_name="Manzana", quantity=1,
                            carrier_entity_id=protagonist_id, location="Claro del bosque",
                            reason="Compra explícita de la campaña.", event_ref=ref,
                            cost=2, currency_key="monedas"
                        )]
                    )
                if "Recojo una piedra" in text:
                    ref = f"campaign-pickup-{index}"
                    return NarratorResponse(
                        narration=f"Hallazgo registrado en el turno {index}.",
                        events=[EventProposal(
                            ref=ref, kind="object", entity_id=protagonist_id,
                            description="El protagonista recoge una piedra común del suelo.",
                            witness_ids=audience
                        )],
                        inventory_ops=[InventoryOperation(
                            operation="acquire", item_name="Piedra", quantity=1,
                            carrier_entity_id=protagonist_id, location="Claro del bosque",
                            reason="Recogida explícita de la campaña.", event_ref=ref,
                            cost=0, currency_key="monedas"
                        )]
                    )
                return NarratorResponse(
                    narration=f"La escena continúa de forma controlada en el turno {index}.",
                    elapsed_minutes=1
                )

        original_factory = main_module.make_provider
        monkeypatch.setattr(
            main_module, "make_provider",
            lambda name, settings: CampaignProvider() if name == "mock" else original_factory(name, settings)
        )

        def read_session_tables():
            with database.connection() as conn:
                return {
                    table: [
                        dict(row) for row in conn.execute(
                            f"SELECT * FROM {table} WHERE session_id=? ORDER BY rowid",
                            (session_id,)
                        ).fetchall()
                    ]
                    for table in main_module.RESTORE_SESSION_TABLES
                }

        def submit_campaign_turn(index):
            request_id = f"mixed-campaign-turn-{index:03d}"
            if index == 15:
                text = "/salto 1 minuto -> Posada"
                visibility, recipient_id = "scene", ""
            elif index == 16:
                text = "/salto 1 minuto -> Claro del bosque"
                visibility, recipient_id = "scene", ""
            elif index % 10 == 0:
                text = f"CAMPAIGN {index:02d}: Compro una manzana por dos monedas."
                visibility, recipient_id = "scene", ""
            elif index % 7 == 0:
                text = f"CAMPAIGN {index:02d}: Recojo una piedra."
                visibility, recipient_id = "scene", ""
            elif index % 9 == 0:
                text = f"CAMPAIGN {index:02d}: Esto es confidencial: {secret}."
                visibility, recipient_id = "private", maelis_id
            else:
                text = f"CAMPAIGN {index:02d}: Observo el entorno y continúo."
                visibility, recipient_id = "scene", ""

            if index == 24:
                prepared = client.post(
                    f"/api/sessions/{session_id}/manual-prompt",
                    json={"text": text, "provider": "gemini_web", "visibility": visibility}
                )
                assert prepared.status_code == 200, prepared.text
                before_state = client.get(f"/api/sessions/{session_id}/state").json()
                before_effect_tables = {
                    table: rows for table, rows in read_session_tables().items()
                    if table not in {"messages", "snapshots"}
                }
                common = {
                    "request_id": request_id, "text": text, "provider": "gemini_web",
                    "visibility": visibility, "recipient_id": recipient_id,
                    "manual_context_hash": prepared.json()["context_hash"]
                }
                truncated = client.post(
                    f"/api/sessions/{session_id}/turns",
                    json={**common, "external_response": '{"narration":"respuesta truncada'}
                )
                assert truncated.status_code == 502, truncated.text
                assert client.get(f"/api/sessions/{session_id}/state").json() == before_state
                after_effect_tables = {
                    table: rows for table, rows in read_session_tables().items()
                    if table not in {"messages", "snapshots"}
                }
                assert after_effect_tables == before_effect_tables
                corrected = json.dumps({
                    "narration": "Respuesta corregida tras el JSON truncado.",
                    "events": [], "state_changes": [], "elapsed_minutes": 1,
                    "movements": [], "inventory_ops": [], "resource_ops": [],
                    "power_uses": [], "pending": []
                }, ensure_ascii=False)
                retried = client.post(
                    f"/api/sessions/{session_id}/turns",
                    json={**common, "external_response": corrected}
                )
                assert retried.status_code == 200, retried.text
                return retried.json()

            if index == 25:
                # Simulate a process that died after persisting the request marker.
                turn_id = "campaign-interrupted-" + uuid.uuid4().hex
                before_state = client.get(f"/api/sessions/{session_id}/state").json()
                with database.transaction() as conn:
                    turn_index = int(conn.execute(
                        "SELECT COALESCE(MAX(turn_index),0)+1 AS n FROM messages WHERE session_id=?",
                        (session_id,)
                    ).fetchone()["n"])
                    audience = [
                        row["entity_id"] for row in conn.execute(
                            "SELECT entity_id FROM session_presence WHERE session_id=? AND location=("
                            "SELECT current_location FROM sessions WHERE id=?)",
                            (session_id, session_id)
                        ).fetchall()
                    ]
                    conn.execute(
                        "INSERT INTO messages(id,session_id,turn_id,client_request_id,turn_index,role,"
                        "recipient_entity_id,content,provider,generation_status,metadata_json) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            uuid.uuid4().hex, session_id, turn_id, request_id, turn_index,
                            "user", "", text, "mock", "processing",
                            json.dumps({
                                "visibility": "scene", "audience_ids": audience,
                                "processing_owner_pid": 2**31 - 1
                            })
                        )
                    )
                    main_module.create_turn_snapshot(conn, session_id, turn_id, turn_index)
                assert main_module.recover_interrupted_turns() == 1
                assert client.get(f"/api/sessions/{session_id}/state").json() == before_state
                retried = client.post(
                    f"/api/sessions/{session_id}/turns",
                    json={"request_id": request_id, "text": text, "provider": "mock", "visibility": visibility}
                )
                assert retried.status_code == 200, retried.text
                return retried.json()

            response = client.post(
                f"/api/sessions/{session_id}/turns",
                json={
                    "request_id": request_id, "text": text, "provider": "mock",
                    "visibility": visibility, "recipient_id": recipient_id
                }
            )
            assert response.status_code == 200, f"Turno {index}: {response.text}"

            if index == 9:
                # The private fact must be visible to Maelis but not to Ivar in the same scene.
                with database.connection() as conn:
                    session = session_row(conn, session_id)
                    scene_ids = [
                        row["entity_id"] for row in conn.execute(
                            "SELECT entity_id FROM session_presence WHERE session_id=? AND location=?",
                            (session_id, session["current_location"])
                        ).fetchall()
                    ]
                    ivar_context = build_context(
                        conn, session, "¿Qué secreto conoce Ivar?", ivar_id,
                        "campaign-privacy-ivar", visibility="scene", audience_ids=scene_ids
                    )
                    maelis_context = build_context(
                        conn, session, "¿Qué secreto conoce Maelis?", maelis_id,
                        "campaign-privacy-maelis", visibility="private",
                        audience_ids=[protagonist_id, maelis_id]
                    )
                assert secret not in json.dumps(ivar_context, ensure_ascii=False)
                assert secret in json.dumps(maelis_context, ensure_ascii=False)
            return response.json()

        for index in range(1, 26):
            submit_campaign_turn(index)

        # Save the full persisted state at the midpoint.
        before_restore_state = client.get(f"/api/sessions/{session_id}/state").json()
        before_restore_messages = client.get(f"/api/sessions/{session_id}/messages").json()
        before_restore_tables = read_session_tables()
        backup = client.post(f"/api/sessions/{session_id}/backup", json={})
        assert backup.status_code == 200, backup.text
        backup_path = Path(backup.json()["path"])
        with sqlite3.connect(backup_path) as conn:
            assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"

        # Add mutations after the backup, then prove restore returns byte-for-byte-equivalent rows.
        for index in (26, 27, 28):
            submit_campaign_turn(index)
        restored = client.post(
            f"/api/sessions/{session_id}/restore",
            json={"backup_name": backup.json()["backup_name"], "confirmation": "RESTAURAR"}
        )
        assert restored.status_code == 200, restored.text
        assert client.get(f"/api/sessions/{session_id}/state").json() == before_restore_state
        assert client.get(f"/api/sessions/{session_id}/messages").json() == before_restore_messages
        assert read_session_tables() == before_restore_tables

        for index in range(26, 51):
            submit_campaign_turn(index)

        final_state = client.get(f"/api/sessions/{session_id}/state").json()
        final_messages = client.get(f"/api/sessions/{session_id}/messages").json()
        assert len([m for m in final_messages if m["role"] == "user"]) == 50
        assert len([
            m for m in final_messages
            if m["role"] == "assistant" and m["generation_status"] == "complete"
        ]) == 50
        assert final_state["state"]["minute_of_day"] == 530
        assert any(item["display_name"] == "Piedra" and item["quantity"] >= 1 for item in final_state["inventory"])
        assert any(item["display_name"] == "Manzana" and item["quantity"] >= 3 for item in final_state["inventory"])
        assert next(r["quantity"] for r in final_state["resources"] if r["resource_key"] == "monedas") == 90

def test_short_eco_command_authorizes_one_valid_power_attempt():
    with TestClient(app) as client:
        seed = client.post("/api/demo/seed", json={}).json()
        world_id, session_id = seed["world_id"], seed["session_id"]
        entities = client.get(f"/api/worlds/{world_id}/entities").json()
        protagonist = next(entity for entity in entities if entity["kind"] == "protagonist")
        maelis = next(entity for entity in entities if entity["name"] == "Maelis Orven")

        prepared = client.post(
            f"/api/sessions/{session_id}/manual-prompt",
            json={"text": "/eco", "provider": "chatgpt_web", "visibility": "scene"}
        )
        assert prepared.status_code == 200, prepared.text

        external = json.dumps({
            "narration": "Intentas activar Eco sobre Maelis. El resultado aún no permite confirmar ningún cambio de memoria.",
            "events": [{
                "ref": "eco-event-1", "kind": "power", "entity_id": maelis["id"],
                "description": "El protagonista inicia un intento de Eco dirigido a Maelis.",
                "witness_ids": [protagonist["id"], maelis["id"]]
            }],
            "state_changes": [], "elapsed_minutes": 1, "movements": [],
            "inventory_ops": [], "resource_ops": [],
            "power_uses": [{
                "ability_key": "eco", "target_entity_id": maelis["id"],
                "event_ref": "eco-event-1", "result": "Intento registrado.",
                "cost": 1
            }],
            "pending": []
        }, ensure_ascii=False)
        response = client.post(
            f"/api/sessions/{session_id}/turns",
            json={
                "request_id": "short-eco-command-0001", "text": "/eco",
                "provider": "chatgpt_web", "visibility": "scene",
                "external_response": external,
                "manual_context_hash": prepared.json()["context_hash"]
            }
        )
        assert response.status_code == 200, response.text
        with database.connection() as conn:
            uses = conn.execute(
                "SELECT ability_key,target_entity_id FROM ability_uses WHERE session_id=? AND target_entity_id=?",
                (session_id, maelis["id"])
            ).fetchall()
        assert len(uses) == 1
        state = client.get(f"/api/sessions/{session_id}/state").json()
        attempts = next(item["attempts"] for item in state["eco_uses"] if item["target_entity_id"] == maelis["id"])
        assert attempts == 1


def test_eco_aliases_are_one_shared_power_and_cannot_double_count_in_a_turn():
    with TestClient(app) as client:
        seed = client.post("/api/demo/seed", json={}).json()
        world_id, session_id = seed["world_id"], seed["session_id"]
        entities = client.get(f"/api/worlds/{world_id}/entities").json()
        protagonist = next(entity for entity in entities if entity["kind"] == "protagonist")
        maelis = next(entity for entity in entities if entity["name"] == "Maelis Orven")

        user_text = "Intento usar Eco sobre Maelis."
        prepared = client.post(
            f"/api/sessions/{session_id}/manual-prompt",
            json={"text": user_text, "provider": "gemini_web", "visibility": "scene"}
        )
        assert prepared.status_code == 200, prepared.text
        events = []
        for ref in ("eco-event-a", "eco-event-b"):
            events.append({
                "ref": ref, "kind": "power", "entity_id": maelis["id"],
                "description": "Se propone un intento de Eco sobre Maelis.",
                "witness_ids": [protagonist["id"], maelis["id"]]
            })
        external = json.dumps({
            "narration": "El mismo intento aparece descrito de dos formas; no se duplica el efecto.",
            "events": events, "state_changes": [], "elapsed_minutes": 1,
            "movements": [], "inventory_ops": [], "resource_ops": [],
            "power_uses": [
                {
                    "ability_key": "eco", "target_entity_id": maelis["id"],
                    "event_ref": "eco-event-a", "result": "Intento A.",
                    "cost": 1
                },
                {
                    "ability_key": "hipnosis", "target_entity_id": maelis["id"],
                    "event_ref": "eco-event-b", "result": "Intento B.",
                    "cost": 1
                }
            ],
            "pending": []
        }, ensure_ascii=False)
        response = client.post(
            f"/api/sessions/{session_id}/turns",
            json={
                "request_id": "eco-alias-duplicate-0001", "text": user_text,
                "provider": "gemini_web", "visibility": "scene",
                "external_response": external,
                "manual_context_hash": prepared.json()["context_hash"]
            }
        )
        assert response.status_code == 200, response.text
        with database.connection() as conn:
            count = conn.execute(
                "SELECT COUNT(*) FROM ability_uses WHERE session_id=? AND target_entity_id=? "
                "AND ability_key IN ('eco','eco_humano','hipnosis')",
                (session_id, maelis["id"])
            ).fetchone()[0]
        assert count == 0
        assert sum("mismo poder" in note for note in response.json()["pending_notes"]) == 2


def test_power_use_is_rejected_when_source_event_type_or_target_does_not_match():
    with TestClient(app) as client:
        seed = client.post("/api/demo/seed", json={}).json()
        world_id, session_id = seed["world_id"], seed["session_id"]
        entities = client.get(f"/api/worlds/{world_id}/entities").json()
        protagonist = next(entity for entity in entities if entity["kind"] == "protagonist")
        maelis = next(entity for entity in entities if entity["name"] == "Maelis Orven")
        prepared = client.post(
            f"/api/sessions/{session_id}/manual-prompt",
            json={"text": "/eco", "provider": "chatgpt_web", "visibility": "scene"}
        )
        assert prepared.status_code == 200, prepared.text
        external = json.dumps({
            "narration": "La respuesta describe eventos que no justifican los usos de poder propuestos.",
            "events": [
                {
                    "ref": "not-a-power-event", "kind": "object",
                    "entity_id": maelis["id"],
                    "description": "Maelis mira un objeto que está sobre la mesa.",
                    "witness_ids": [protagonist["id"], maelis["id"]]
                },
                {
                    "ref": "wrong-power-target", "kind": "power",
                    "entity_id": maelis["id"],
                    "description": "Un intento de poder sobre Maelis.",
                    "witness_ids": [protagonist["id"], maelis["id"]]
                }
            ],
            "state_changes": [], "elapsed_minutes": 1, "movements": [],
            "inventory_ops": [], "resource_ops": [],
            "power_uses": [
                {
                    "ability_key": "eco", "target_entity_id": maelis["id"],
                    "event_ref": "not-a-power-event", "result": "Propuesta sin evento de poder.",
                    "cost": 1
                },
                {
                    "ability_key": "eco", "target_entity_id": protagonist["id"],
                    "event_ref": "wrong-power-target", "result": "El objetivo no coincide con el evento.",
                    "cost": 1
                }
            ],
            "pending": []
        }, ensure_ascii=False)
        response = client.post(
            f"/api/sessions/{session_id}/turns",
            json={
                "request_id": "eco-source-validation-001",
                "text": "/eco", "provider": "chatgpt_web", "visibility": "scene",
                "external_response": external,
                "manual_context_hash": prepared.json()["context_hash"]
            }
        )
        assert response.status_code == 200, response.text
        assert any("tipo power" in note for note in response.json()["pending_notes"])
        assert any("no coincide" in note for note in response.json()["pending_notes"])
        with database.connection() as conn:
            uses = conn.execute(
                "SELECT COUNT(*) FROM ability_uses WHERE session_id=?", (session_id,)
            ).fetchone()[0]
        assert uses == 0


def test_session_backup_can_be_listed_and_restored_without_touching_other_sessions():
    with TestClient(app) as client:
        seed = client.post("/api/demo/seed", json={}).json()
        world_id, session_id = seed["world_id"], seed["session_id"]
        entities = client.get(f"/api/worlds/{world_id}/entities").json()
        protagonist = next(entity for entity in entities if entity["kind"] == "protagonist")
        maelis = next(entity for entity in entities if entity["name"] == "Maelis Orven")

        other_created = client.post(
            f"/api/worlds/{world_id}/sessions",
            json={
                "name": "Partida que no se debe tocar",
                "location": "Aldea del Este",
                "day": 3,
                "minute_of_day": 620,
                "protagonist_entity_id": protagonist["id"],
                "present_entity_ids": [maelis["id"]],
                "initial_inventory": [{"name": "llave azul", "quantity": 2}],
                "initial_resources": [{"key": "monedas", "name": "Monedas", "quantity": 25, "unit": "monedas"}]
            }
        )
        assert other_created.status_code == 200, other_created.text
        other_session_id = other_created.json()["id"]
        other_before = client.get(f"/api/sessions/{other_session_id}/state").json()

        first_turn = client.post(
            f"/api/sessions/{session_id}/turns",
            json={"request_id": "restore-snapshot-turn-001", "text": "Miro alrededor.", "provider": "mock"}
        )
        assert first_turn.status_code == 200, first_turn.text
        snapshot_state = client.get(f"/api/sessions/{session_id}/state").json()
        snapshot_messages = client.get(f"/api/sessions/{session_id}/messages").json()
        with database.connection() as conn:
            snapshot_events = [
                dict(row) for row in conn.execute(
                    "SELECT id,turn_id,external_ref,kind,entity_id,description,witnesses_json,status "
                    "FROM events WHERE session_id=? ORDER BY created_at,id", (session_id,)
                ).fetchall()
            ]

        backup_response = client.post(f"/api/sessions/{session_id}/backup", json={})
        assert backup_response.status_code == 200, backup_response.text
        backup_name = backup_response.json()["backup_name"]
        listed = client.get(f"/api/sessions/{session_id}/backups")
        assert listed.status_code == 200
        assert any(item["name"] == backup_name and item["size_bytes"] > 0 for item in listed.json()["backups"])

        later_turn = client.post(
            f"/api/sessions/{session_id}/turns",
            json={"request_id": "restore-snapshot-turn-002", "text": "Sigo.", "provider": "mock"}
        )
        assert later_turn.status_code == 200, later_turn.text
        assert len(client.get(f"/api/sessions/{session_id}/messages").json()) == 4

        bad_path = client.post(
            f"/api/sessions/{session_id}/restore",
            json={"backup_name": "../outside.sqlite3", "confirmation": "RESTAURAR"}
        )
        assert bad_path.status_code == 422

        # A saved processing marker must block restore so it cannot erase an active turn.
        with database.transaction() as conn:
            conn.execute(
                "INSERT INTO messages(id,session_id,turn_id,client_request_id,turn_index,role,recipient_entity_id,content,provider,generation_status,metadata_json) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                ("restore-processing-row", session_id, "restore-processing-turn",
                 "restore-processing-request-001", 999, "user", "", "in progress",
                 "mock", "processing", "{}")
            )
        blocked = client.post(
            f"/api/sessions/{session_id}/restore",
            json={"backup_name": backup_name, "confirmation": "RESTAURAR"}
        )
        assert blocked.status_code == 409
        with database.transaction() as conn:
            conn.execute("DELETE FROM messages WHERE id='restore-processing-row'")

        restored = client.post(
            f"/api/sessions/{session_id}/restore",
            json={"backup_name": backup_name, "confirmation": "RESTAURAR"}
        )
        assert restored.status_code == 200, restored.text
        assert restored.json()["restored"] is True
        assert client.get(f"/api/sessions/{session_id}/state").json() == snapshot_state
        assert client.get(f"/api/sessions/{session_id}/messages").json() == snapshot_messages
        with database.connection() as conn:
            restored_events = [
                dict(row) for row in conn.execute(
                    "SELECT id,turn_id,external_ref,kind,entity_id,description,witnesses_json,status "
                    "FROM events WHERE session_id=? ORDER BY created_at,id", (session_id,)
                ).fetchall()
            ]
        assert restored_events == snapshot_events
        assert client.get(f"/api/sessions/{other_session_id}/state").json() == other_before


def test_restore_constraint_failure_rolls_back_all_changes_to_the_active_session():
    import sqlite3

    with TestClient(app) as client:
        seed = client.post("/api/demo/seed", json={}).json()
        session_id = seed["session_id"]
        first = client.post(
            f"/api/sessions/{session_id}/turns",
            json={
                "request_id": "restore-rollback-seed-turn-001",
                "text": "Miro alrededor.",
                "provider": "mock",
                "visibility": "scene"
            }
        )
        assert first.status_code == 200, first.text
        before_state = client.get(f"/api/sessions/{session_id}/state").json()
        before_messages = client.get(f"/api/sessions/{session_id}/messages").json()
        with database.connection() as conn:
            before_tables = {
                table: [
                    dict(row) for row in conn.execute(
                        f"SELECT * FROM {table} WHERE session_id=? ORDER BY rowid", (session_id,)
                    ).fetchall()
                ]
                for table in main_module.RESTORE_SESSION_TABLES
            }

        backup = client.post(f"/api/sessions/{session_id}/backup", json={})
        assert backup.status_code == 200, backup.text
        backup_name = backup.json()["backup_name"]
        backup_path = database.path.parent / "backups" / backup_name

        # Make a well-formed SQLite backup with a relaxed historical inventory schema.
        # The source passes its own checks, but the active schema rejects a negative quantity.
        with sqlite3.connect(backup_path) as conn:
            conn.execute("PRAGMA foreign_keys=OFF")
            conn.execute("ALTER TABLE inventory_items RENAME TO inventory_items_legacy")
            conn.execute("""
                CREATE TABLE inventory_items (
                    id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
                    item_key TEXT NOT NULL,
                    display_name TEXT NOT NULL,
                    quantity INTEGER NOT NULL,
                    condition TEXT NOT NULL DEFAULT 'normal',
                    carrier_entity_id TEXT NOT NULL DEFAULT '',
                    location TEXT NOT NULL DEFAULT '',
                    properties_json TEXT NOT NULL DEFAULT '{}',
                    last_event_id TEXT,
                    UNIQUE(session_id, item_key)
                )
            """)
            conn.execute("""
                INSERT INTO inventory_items
                    (id,session_id,item_key,display_name,quantity,condition,
                     carrier_entity_id,location,properties_json,last_event_id)
                SELECT id,session_id,item_key,display_name,quantity,condition,
                       carrier_entity_id,location,properties_json,last_event_id
                FROM inventory_items_legacy
            """)
            conn.execute("DROP TABLE inventory_items_legacy")
            row = conn.execute(
                "SELECT id FROM inventory_items WHERE session_id=? ORDER BY rowid LIMIT 1",
                (session_id,)
            ).fetchone()
            if row:
                conn.execute("UPDATE inventory_items SET quantity=-1 WHERE id=?", (row[0],))
            else:
                conn.execute(
                    "INSERT INTO inventory_items "
                    "(id,session_id,item_key,display_name,quantity,condition,carrier_entity_id,location) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    (uuid.uuid4().hex, session_id, "corrupt-test-item", "Objeto de prueba", -1, "normal", "", "")
                )
            conn.commit()
            assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert conn.execute("PRAGMA foreign_key_check").fetchone() is None

        failed_restore = client.post(
            f"/api/sessions/{session_id}/restore",
            json={"backup_name": backup_name, "confirmation": "RESTAURAR"}
        )
        assert failed_restore.status_code == 422, failed_restore.text
        assert "restauración se canceló" in failed_restore.json()["detail"]
        assert client.get(f"/api/sessions/{session_id}/state").json() == before_state
        assert client.get(f"/api/sessions/{session_id}/messages").json() == before_messages
        with database.connection() as conn:
            after_tables = {
                table: [
                    dict(row) for row in conn.execute(
                        f"SELECT * FROM {table} WHERE session_id=? ORDER BY rowid", (session_id,)
                    ).fetchall()
                ]
                for table in main_module.RESTORE_SESSION_TABLES
            }
        assert after_tables == before_tables


def test_restore_rejects_backup_when_world_canon_has_changed():
    with TestClient(app) as client:
        seed = client.post("/api/demo/seed", json={}).json()
        world_id, session_id = seed["world_id"], seed["session_id"]
        backup = client.post(f"/api/sessions/{session_id}/backup", json={})
        assert backup.status_code == 200, backup.text

        changed = client.post(
            f"/api/worlds/{world_id}/entities",
            json={"name": "Personaje añadido después de la copia", "kind": "character", "profile": "Cambio posterior al backup."}
        )
        assert changed.status_code == 200, changed.text
        before = client.get(f"/api/sessions/{session_id}/state").json()

        response = client.post(
            f"/api/sessions/{session_id}/restore",
            json={"backup_name": backup.json()["backup_name"], "confirmation": "RESTAURAR"}
        )
        assert response.status_code == 409
        assert "canon" in response.json()["detail"].lower()
        assert client.get(f"/api/sessions/{session_id}/state").json() == before


def test_restore_accepts_legacy_backup_without_presence_status():
    import sqlite3

    with TestClient(app) as client:
        seed = client.post("/api/demo/seed", json={}).json()
        world_id, session_id = seed["world_id"], seed["session_id"]
        entities = client.get(f"/api/worlds/{world_id}/entities").json()
        maelis = next(entity for entity in entities if entity["name"] == "Maelis Orven")
        current_location = client.get(f"/api/sessions/{session_id}/state").json()["state"]["location"]

        # Create the checkpoint while Maelis is outside the active scene.
        with database.transaction() as conn:
            conn.execute(
                "UPDATE session_presence SET location=?,presence_status='away' "
                "WHERE session_id=? AND entity_id=?",
                ("Aldea Lejana", session_id, maelis["id"])
            )
        backup = client.post(f"/api/sessions/{session_id}/backup", json={})
        assert backup.status_code == 200, backup.text
        backup_name = backup.json()["backup_name"]
        backup_path = database.path.parent / "backups" / backup_name

        # Rewrite only the backup's presence table into the historical shape.
        with sqlite3.connect(backup_path) as conn:
            conn.execute("PRAGMA foreign_keys=OFF")
            conn.execute("ALTER TABLE session_presence RENAME TO session_presence_current")
            conn.execute("""
                CREATE TABLE session_presence (
                    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
                    entity_id TEXT NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
                    location TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY(session_id, entity_id)
                )
            """)
            conn.execute(
                "INSERT INTO session_presence(session_id,entity_id,location) "
                "SELECT session_id,entity_id,location FROM session_presence_current"
            )
            conn.execute("DROP TABLE session_presence_current")
            conn.commit()
            assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert conn.execute("PRAGMA foreign_key_check").fetchone() is None

        # Change the active state after the checkpoint, then restore the old format.
        with database.transaction() as conn:
            conn.execute(
                "UPDATE session_presence SET location=?,presence_status='present' "
                "WHERE session_id=? AND entity_id=?",
                (current_location, session_id, maelis["id"])
            )
        response = client.post(
            f"/api/sessions/{session_id}/restore",
            json={"backup_name": backup_name, "confirmation": "RESTAURAR"}
        )
        assert response.status_code == 200, response.text

        state = client.get(f"/api/sessions/{session_id}/state").json()
        restored_maelis = next(item for item in state["participants"] if item["id"] == maelis["id"])
        assert restored_maelis["location"] == "Aldea Lejana"
        assert restored_maelis["presence_status"] == "away"
        with database.connection() as conn:
            stored = conn.execute(
                "SELECT location,presence_status FROM session_presence "
                "WHERE session_id=? AND entity_id=?",
                (session_id, maelis["id"])
            ).fetchone()
        assert stored["location"] == "Aldea Lejana"
        assert stored["presence_status"] == "away"


def test_legacy_audience_metadata_fails_closed_without_source_or_witnesses():
    with TestClient(app) as client:
        seed = client.post("/api/demo/seed", json={}).json()
        session_id = seed["session_id"]
        world_id = seed["world_id"]
        entities = client.get(f"/api/worlds/{world_id}/entities").json()
        maelis = next(entity for entity in entities if entity["name"] == "Maelis Orven")
        ivar = next(entity for entity in entities if entity["name"] == "Ivar Dalen")

        old_turn_id = uuid.uuid4().hex
        old_user_id = uuid.uuid4().hex
        old_assistant_id = uuid.uuid4().hex
        private_event_id = uuid.uuid4().hex
        unknown_event_id = uuid.uuid4().hex
        with database.transaction() as conn:
            # These are historical rows from before audience_ids/visibility existed.
            conn.execute(
                "INSERT INTO messages(id,session_id,turn_id,turn_index,role,recipient_entity_id,"
                "content,provider,generation_status,metadata_json) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (old_user_id, session_id, old_turn_id, 1, "user", maelis["id"],
                 "Frase heredada confidencial para Maelis", "mock", "complete", "{}")
            )
            conn.execute(
                "INSERT INTO messages(id,session_id,turn_id,turn_index,role,recipient_entity_id,"
                "content,provider,generation_status,metadata_json) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (old_assistant_id, session_id, old_turn_id, 1, "assistant", maelis["id"],
                 "Respuesta heredada solo para Maelis", "mock", "complete", "{}")
            )
            conn.execute(
                "INSERT INTO events(id,session_id,turn_id,external_ref,kind,entity_id,description,"
                "witnesses_json,status,source_message_id) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (private_event_id, session_id, old_turn_id, "legacy-private-event", "dialogue",
                 maelis["id"], "Hecho heredado de conversación dirigida a Maelis", "[]",
                 "recorded", old_user_id)
            )
            # This older event has neither a resolvable source message nor witnesses.
            conn.execute(
                "INSERT INTO events(id,session_id,turn_id,external_ref,kind,entity_id,description,"
                "witnesses_json,status,source_message_id) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (unknown_event_id, session_id, uuid.uuid4().hex, "legacy-unscoped-event", "world",
                 "", "Hecho antiguo sin fuente ni testigos", "[]", "recorded", "")
            )

        with database.connection() as conn:
            session = session_row(conn, session_id)
            maelis_context = build_context(
                conn, session, "¿Qué conversamos?", maelis["id"],
                "future-maelis-turn", visibility="scene", include_diagnostics=True
            )
            ivar_context = build_context(
                conn, session, "¿Qué conversamos?", ivar["id"],
                "future-ivar-turn", visibility="scene", include_diagnostics=True
            )

        maelis_messages = [item["content"] for item in maelis_context["recent_messages"]]
        ivar_messages = [item["content"] for item in ivar_context["recent_messages"]]
        assert any("Frase heredada confidencial" in item for item in maelis_messages)
        assert any("Respuesta heredada solo para Maelis" in item for item in maelis_messages)
        assert not any("Frase heredada confidencial" in item for item in ivar_messages)
        assert not any("Respuesta heredada solo para Maelis" in item for item in ivar_messages)

        maelis_events = [item["description"] for item in maelis_context["recent_events"]]
        ivar_events = [item["description"] for item in ivar_context["recent_events"]]
        assert any("dirigida a Maelis" in item for item in maelis_events)
        assert not any("dirigida a Maelis" in item for item in ivar_events)
        assert not any("sin fuente ni testigos" in item for item in maelis_events)
        assert not any("sin fuente ni testigos" in item for item in ivar_events)

        for context in (maelis_context, ivar_context):
            diagnostics = context["_diagnostics"]
            excluded = next(
                item for item in diagnostics["excluded_events"]
                if item["event_id"] == unknown_event_id
            )
            assert "sin mensaje fuente ni testigos" in excluded["reason"]


def test_legacy_messages_without_audience_or_explicit_recipient_are_excluded_from_every_npc():
    with TestClient(app) as client:
        seed = client.post("/api/demo/seed", json={}).json()
        session_id, world_id = seed["session_id"], seed["world_id"]
        entities = client.get(f"/api/worlds/{world_id}/entities").json()
        maelis = next(entity for entity in entities if entity["name"] == "Maelis Orven")
        ivar = next(entity for entity in entities if entity["name"] == "Ivar Dalen")
        message_ids = {}
        with database.transaction() as conn:
            for key, role, text, metadata in [
                ("legacy-user", "user", "Texto antiguo sin audiencia", "{}"),
                ("legacy-assistant", "assistant", "Respuesta antigua sin audiencia", "{}"),
                ("empty-scene", "assistant", "Texto de escena sin destinatarios", json.dumps({
                    "visibility": "scene", "audience_ids": []
                })),
            ]:
                message_id = uuid.uuid4().hex
                message_ids[key] = message_id
                conn.execute(
                    "INSERT INTO messages(id,session_id,turn_id,turn_index,role,recipient_entity_id,"
                    "content,provider,generation_status,metadata_json) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (
                        message_id, session_id, "legacy-unscoped-" + key, 1, role, "",
                        text, "mock", "complete", metadata,
                    ),
                )

        with database.connection() as conn:
            session = session_row(conn, session_id)
            maelis_context = build_context(
                conn, session, "¿Qué recuerdas?", maelis["id"],
                "legacy-maelis-next", visibility="scene", include_diagnostics=True,
            )
            ivar_context = build_context(
                conn, session, "¿Qué recuerdas?", ivar["id"],
                "legacy-ivar-next", visibility="scene", include_diagnostics=True,
            )

        for context in (maelis_context, ivar_context):
            contents = [item["content"] for item in context["recent_messages"]]
            assert not any("Texto antiguo sin audiencia" in value for value in contents)
            assert not any("Respuesta antigua sin audiencia" in value for value in contents)
            assert not any("Texto de escena sin destinatarios" in value for value in contents)
            excluded = {
                item["message_id"]: item["reason"]
                for item in context["_diagnostics"]["excluded_messages"]
                if item["message_id"] in set(message_ids.values())
            }
            assert set(excluded) == set(message_ids.values())
            assert "sin audiencia ni destinatario" in excluded[message_ids["legacy-user"]]
            assert "sin audiencia ni destinatario" in excluded[message_ids["legacy-assistant"]]
            assert "sin audiencia registrada" in excluded[message_ids["empty-scene"]]


def test_undo_and_regenerate_private_turn_never_leaks_to_scene_bystanders(monkeypatch):
    with TestClient(app) as client:
        seed = client.post("/api/demo/seed", json={}).json()
        world_id, session_id = seed["world_id"], seed["session_id"]
        entities = client.get(f"/api/worlds/{world_id}/entities").json()
        maelis = next(entity for entity in entities if entity["name"] == "Maelis Orven")
        ivar = next(entity for entity in entities if entity["name"] == "Ivar Dalen")
        with database.connection() as conn:
            protagonist_id = session_row(conn, session_id)["protagonist_entity_id"]
        private_code = "ORQUIDEA-314"

        class PrivateProvider:
            name = "mock"

            async def generate(self, payload):
                audience = list(payload["context"]["audience_ids"])
                return NarratorResponse(
                    narration=f"Maelis susurra el código privado {private_code}.",
                    elapsed_minutes=1,
                    events=[
                        EventProposal(
                            ref="private-undo-regenerate-code",
                            kind="dialogue",
                            entity_id=maelis["id"],
                            description=f"Maelis reveló el código confidencial {private_code}.",
                            witness_ids=audience
                        )
                    ]
                )

        monkeypatch.setattr(
            main_module, "make_provider",
            lambda provider_name, settings: PrivateProvider()
        )
        payload = {
            "request_id": "private-undo-regenerate-001",
            "text": "Le pregunto a Maelis si conoce algún código.",
            "recipient_id": maelis["id"],
            "provider": "mock",
            "visibility": "private"
        }

        first = client.post(f"/api/sessions/{session_id}/turns", json=payload)
        assert first.status_code == 200, first.text
        turn_id = first.json()["turn_id"]
        assert private_code in first.json()["narration"]

        def preview(recipient_id, visibility="scene"):
            return client.post(
                f"/api/sessions/{session_id}/context-preview",
                json={
                    "text": "¿Qué código conoce Maelis?",
                    "recipient_id": recipient_id,
                    "visibility": visibility
                }
            )

        def assert_secret_absent(context_response):
            assert context_response.status_code == 200, context_response.text
            context = context_response.json()["context"]
            assert not any(private_code in item["content"] for item in context["recent_messages"])
            assert not any(private_code in item["description"] for item in context["recent_events"])

        # The ordinary scene context excludes the private exchange even before undo.
        assert_secret_absent(preview(ivar["id"]))

        undone = client.post(f"/api/sessions/{session_id}/turns/{turn_id}/undo", json={})
        assert undone.status_code == 200, undone.text
        assert undone.json()["undone"] is True

        # Undo must also remove its narration/event from the active context, not
        # merely restore the numerical world state.
        assert_secret_absent(preview(ivar["id"]))
        with database.connection() as conn:
            audited = conn.execute(
                "SELECT status,turn_id,description FROM events WHERE session_id=? AND external_ref=?",
                (session_id, "private-undo-regenerate-code")
            ).fetchone()
            assert audited is not None
            assert audited["status"] == "rejected"
            assert audited["turn_id"] == undone.json()["audit_turn_id"]

        # Regenerating the same request reuses its turn slot, but must keep the
        # original private visibility/audience attached to the new response.
        regenerated = client.post(f"/api/sessions/{session_id}/turns", json=payload)
        assert regenerated.status_code == 200, regenerated.text
        assert regenerated.json()["replayed"] is False
        assert regenerated.json()["turn_id"] == turn_id
        assert_secret_absent(preview(ivar["id"]))

        maelis_context = preview(maelis["id"], visibility="private")
        assert maelis_context.status_code == 200, maelis_context.text
        visible_messages = [item["content"] for item in maelis_context.json()["context"]["recent_messages"]]
        visible_events = [item["description"] for item in maelis_context.json()["context"]["recent_events"]]
        assert any(private_code in content for content in visible_messages)
        assert any(private_code in description for description in visible_events)


def test_cancelled_provider_generation_marks_turn_failed_and_allows_same_request_retry(monkeypatch):
    import asyncio
    from concurrent.futures import CancelledError as FutureCancelledError

    with TestClient(app) as client:
        seed = client.post("/api/demo/seed", json={}).json()
        session_id = seed["session_id"]
        state_before = client.get(f"/api/sessions/{session_id}/state").json()
        counters = {"cancelled": 0, "recovery": 0}

        class CancelledProvider:
            async def generate(self, payload):
                counters["cancelled"] += 1
                raise asyncio.CancelledError("simulated task cancellation")

        class RecoveryProvider:
            async def generate(self, payload):
                counters["recovery"] += 1
                return NarratorResponse(
                    narration="La respuesta recuperada se guardó una sola vez.",
                    elapsed_minutes=1
                )

        monkeypatch.setattr(
            main_module, "make_provider",
            lambda provider_name, settings: CancelledProvider()
        )
        payload = {
            "request_id": "cancelled-provider-recovery-001",
            "text": "Observo el camino y espero una respuesta.",
            "provider": "mock",
            "visibility": "scene"
        }

        # Depending on the ASGI test transport, a propagated cancellation may
        # surface as asyncio.CancelledError or as a 5xx response. Either way,
        # the durable message must be failed, not left in processing.
        try:
            cancelled_response = client.post(
                f"/api/sessions/{session_id}/turns", json=payload
            )
        except (asyncio.CancelledError, FutureCancelledError):
            cancelled_response = None
        if cancelled_response is not None:
            assert cancelled_response.status_code >= 500

        messages = client.get(f"/api/sessions/{session_id}/messages").json()
        failed_user = next(
            message for message in messages
            if message["role"] == "user" and message["content"] == payload["text"]
        )
        assert failed_user["generation_status"] == "failed"
        assert not any(
            message["role"] == "assistant" and message["turn_id"] == failed_user["turn_id"]
            for message in messages
        )
        assert client.get(f"/api/sessions/{session_id}/state").json() == state_before
        assert counters["cancelled"] == 1

        monkeypatch.setattr(
            main_module, "make_provider",
            lambda provider_name, settings: RecoveryProvider()
        )
        retried = client.post(f"/api/sessions/{session_id}/turns", json=payload)
        assert retried.status_code == 200, retried.text
        assert retried.json()["turn_id"] == failed_user["turn_id"]
        assert retried.json()["replayed"] is False
        assert counters["recovery"] == 1

        messages_after = client.get(f"/api/sessions/{session_id}/messages").json()
        assert len([
            message for message in messages_after
            if message["role"] == "user" and message["content"] == payload["text"]
        ]) == 1
        assert len([
            message for message in messages_after
            if message["role"] == "assistant" and message["turn_id"] == failed_user["turn_id"]
        ]) == 1


def test_durable_continuity_events_survive_recent_history_window_and_respect_witnesses():
    with TestClient(app) as client:
        seed = client.post("/api/demo/seed", json={}).json()
        session_id = seed["session_id"]
        with database.transaction() as conn:
            session = session_row(conn, session_id)
            protagonist_id = session["protagonist_entity_id"]
            maelis_id = conn.execute(
                "SELECT id FROM entities WHERE world_id=? AND name='Maelis Orven'",
                (session["world_id"],)
            ).fetchone()["id"]
            ivar_id = conn.execute(
                "SELECT id FROM entities WHERE world_id=? AND name='Ivar Dalen'",
                (session["world_id"],)
            ).fetchone()["id"]
            conn.execute(
                "INSERT INTO relationships(id,session_id,from_entity_id,to_entity_id,axis,value,reason) "
                "VALUES(?,?,?,?,?,?,?)",
                (uuid.uuid4().hex, session_id, maelis_id, ivar_id, "respect", 72,
                 "Respeto demostrado durante una guardia compartida.")
            )
            # Insert the important promise first so it is older than the ordinary
            # scene events and would normally fall outside the six-event window.
            conn.execute(
                "INSERT INTO events(id,session_id,turn_id,external_ref,kind,entity_id,description,"
                "witnesses_json,continuity,importance,status,source_message_id) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (uuid.uuid4().hex, session_id, "old-promise-turn", "promise-1", "promise",
                 protagonist_id, "La arquera prometió volver al refugio antes del anochecer.",
                 json.dumps([protagonist_id]), 1, 5, "recorded", "")
            )
            for index in range(10):
                conn.execute(
                    "INSERT INTO events(id,session_id,turn_id,external_ref,kind,entity_id,description,"
                    "witnesses_json,continuity,importance,status,source_message_id) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (uuid.uuid4().hex, session_id, f"ordinary-turn-{index}", f"ordinary-{index}",
                     "observation", protagonist_id, f"Observación cotidiana número {index}.",
                     json.dumps([protagonist_id]), 0, 1, "recorded", "")
                )
            session = session_row(conn, session_id)
            context = build_context(
                conn, session, "reviso la entrada", "", "preview-continuity",
                visibility="scene", include_diagnostics=True
            )
            assert any(
                item["kind"] == "promise" and "volver al refugio" in item["description"]
                for item in context["continuity_records"]
            )
            assert len(context["continuity_records"]) <= 12
            assert any(
                relation["from_entity_id"] == maelis_id
                and relation["to_entity_id"] == ivar_id
                and relation["axis"] == "respect"
                for relation in context["relationships_in_scene"]
            )
            private_context = build_context(
                conn, session, "hablo con Maelis", maelis_id, "preview-private-continuity",
                visibility="private", audience_ids=[protagonist_id, maelis_id]
            )
            assert not any(
                item["kind"] == "promise"
                for item in private_context["continuity_records"]
            )
            assert not any(
                relation["from_entity_id"] == maelis_id and relation["to_entity_id"] == ivar_id
                for relation in private_context["relationships_in_scene"]
            )

        state_response = client.get(f"/api/sessions/{session_id}/state")
        assert state_response.status_code == 200
        assert any(
            item["kind"] == "promise"
            for item in state_response.json()["continuity_records"]
        )


def test_narrative_variation_cue_is_stable_per_turn_and_avoids_recent_repeats():
    # Seed a world in the isolated test database.
    with TestClient(app) as client:
        seed = client.post("/api/demo/seed", json={}).json()
    session_id = seed["session_id"]
    with database.transaction() as conn:
        first = main_module.narrative_variation_hint(conn, session_id, "preview-next")
        repeated_preview = main_module.narrative_variation_hint(conn, session_id, "preview-next")
        assert first == repeated_preview

        used = []
        for turn_index in range(1, 4):
            cue = main_module.narrative_variation_hint(
                conn, session_id, f"preview-{turn_index}"
            )["cue"]
            # Persist the cue exactly as a completed assistant turn would.
            conn.execute(
                "INSERT INTO messages(id,session_id,turn_id,turn_index,role,recipient_entity_id,"
                "content,provider,generation_status,metadata_json) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (uuid.uuid4().hex, session_id, f"cue-turn-{turn_index}", turn_index,
                 "assistant", "", "Escena de prueba.", "mock", "complete",
                 json.dumps({"variation_cue": cue}))
            )
            used.append(cue)

        next_hint = main_module.narrative_variation_hint(conn, session_id, "preview-four")
        assert next_hint["turn_index"] == 4
        assert next_hint["cue"] not in used


def test_event_continuity_columns_exist_after_fresh_database_initialization():
    with database.connection() as conn:
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(events)").fetchall()}
    assert {"continuity", "importance"} <= columns



def test_world_timeline_can_be_edited_cancelled_and_locked_after_firing():
    with TestClient(app) as client:
        started = client.post(
            "/api/worlds/start",
            json={
                "name": "Mundo de cronología",
                "canon_text": "Canon de prueba.",
                "protagonist_name": "Ari",
                "session_name": "Partida de cronología",
                "location": "Puerto",
                "day": 1,
                "minute_of_day": 480,
            },
        )
        assert started.status_code == 200, started.text
        world_id = started.json()["world_id"]
        session_id = started.json()["session_id"]

        created = client.post(
            f"/api/worlds/{world_id}/timeline",
            json={
                "external_uid": "volcan-test-01",
                "title": "Erupción prevista",
                "description": "El volcán entra en erupción.",
                "scheduled_day": 5,
                "scheduled_minute": 600,
                "location": "Montañas del oeste",
            },
        )
        assert created.status_code == 200, created.text
        event_id = created.json()["id"]
        with database.connection() as conn:
            original_world_signature = main_module._restore_world_signature(conn, world_id)

        # A future event can be edited and disabled before it becomes canon history.
        disabled = client.patch(
            f"/api/worlds/{world_id}/timeline/{event_id}",
            json={"title": "Erupción retrasada", "enabled": False},
        )
        assert disabled.status_code == 200, disabled.text
        assert disabled.json()["event"]["enabled"] == 0
        with database.connection() as conn:
            edited_world_signature = main_module._restore_world_signature(conn, world_id)
        assert edited_world_signature != original_world_signature

        listing = client.get(f"/api/worlds/{world_id}/timeline")
        assert next(row for row in listing.json() if row["id"] == event_id)["title"] == "Erupción retrasada"

        # Re-enabling after moving its date into the past catches up active sessions.
        enabled = client.patch(
            f"/api/worlds/{world_id}/timeline/{event_id}",
            json={"enabled": True, "scheduled_day": 1, "scheduled_minute": 480},
        )
        assert enabled.status_code == 200, enabled.text
        assert enabled.json()["sessions_caught_up"] == 1
        with database.connection() as conn:
            fired_count = conn.execute(
                "SELECT COUNT(*) FROM session_timeline_events WHERE session_id=? AND world_event_id=?",
                (session_id, event_id),
            ).fetchone()[0]
        assert fired_count == 1

        # Once any session has observed the event, its history cannot be rewritten or deleted.
        rewrite = client.patch(
            f"/api/worlds/{world_id}/timeline/{event_id}",
            json={"title": "Historia reescrita"},
        )
        assert rewrite.status_code == 409
        deletion = client.delete(f"/api/worlds/{world_id}/timeline/{event_id}")
        assert deletion.status_code == 409

        # An event that has never fired can be cancelled and removed safely.
        removable = client.post(
            f"/api/worlds/{world_id}/timeline",
            json={
                "external_uid": "encuentro-cancelable",
                "title": "Encuentro pendiente",
                "description": "Un encuentro todavía no ocurrido.",
                "scheduled_day": 8,
                "scheduled_minute": 700,
            },
        )
        assert removable.status_code == 200, removable.text
        removable_id = removable.json()["id"]
        cancelled = client.patch(
            f"/api/worlds/{world_id}/timeline/{removable_id}",
            json={"enabled": False},
        )
        assert cancelled.status_code == 200, cancelled.text
        removed = client.delete(f"/api/worlds/{world_id}/timeline/{removable_id}")
        assert removed.status_code == 200, removed.text




def test_world_timeline_mutations_are_blocked_while_any_turn_in_world_is_processing():
    with TestClient(app) as client:
        started = client.post(
            "/api/worlds/start",
            json={
                "name": "Mundo cronología estable " + uuid.uuid4().hex,
                "protagonist_name": "Ari",
                "session_name": "Partida cronología estable",
                "location": "Aldea",
                "day": 1,
                "minute_of_day": 480,
            },
        )
        assert started.status_code == 200, started.text
        world_id, session_id = started.json()["world_id"], started.json()["session_id"]
        event = client.post(
            f"/api/worlds/{world_id}/timeline",
            json={
                "external_uid": "stable-existing",
                "title": "Festival previsto",
                "description": "El festival comienza más tarde.",
                "scheduled_day": 5,
                "scheduled_minute": 600,
            },
        )
        assert event.status_code == 200, event.text
        event_id = event.json()["id"]

        # This is the durable marker submit_turn leaves while the provider runs
        # outside the SQLite write transaction.
        processing_turn_id = "world-timeline-processing-" + uuid.uuid4().hex
        with database.transaction() as conn:
            next_index = conn.execute(
                "SELECT COALESCE(MAX(turn_index),0)+1 AS n FROM messages WHERE session_id=?",
                (session_id,),
            ).fetchone()["n"]
            conn.execute(
                "INSERT INTO messages(id,session_id,turn_id,client_request_id,turn_index,role,"
                "recipient_entity_id,content,provider,generation_status,metadata_json) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    uuid.uuid4().hex, session_id, processing_turn_id,
                    "world-timeline-processing-" + uuid.uuid4().hex, next_index, "user", "",
                    "Acción en curso", "mock", "processing", "{}",
                ),
            )

        try:
            created_during_turn = client.post(
                f"/api/worlds/{world_id}/timeline",
                json={
                    "external_uid": "stable-created-during-turn",
                    "title": "Nuevo suceso",
                    "description": "No debe entrar durante la generación.",
                    "scheduled_day": 6,
                    "scheduled_minute": 600,
                },
            )
            changed_during_turn = client.patch(
                f"/api/worlds/{world_id}/timeline/{event_id}",
                json={"title": "Título cambiado a mitad del turno"},
            )
            deleted_during_turn = client.delete(
                f"/api/worlds/{world_id}/timeline/{event_id}"
            )
            assert created_during_turn.status_code == 409, created_during_turn.text
            assert changed_during_turn.status_code == 409, changed_during_turn.text
            assert deleted_during_turn.status_code == 409, deleted_during_turn.text
            assert "turno en curso en este mundo" in created_during_turn.json()["detail"].casefold()
            listing = client.get(f"/api/worlds/{world_id}/timeline").json()
            assert len(listing) == 1
            assert listing[0]["id"] == event_id
            assert listing[0]["title"] == "Festival previsto"
        finally:
            with database.transaction() as conn:
                conn.execute(
                    "DELETE FROM messages WHERE session_id=? AND turn_id=?",
                    (session_id, processing_turn_id),
                )


def test_backup_restore_rewinds_world_timeline_firing_ledger():
    import sqlite3

    with TestClient(app) as client:
        started = client.post(
            "/api/worlds/start",
            json={
                "name": "Mundo respaldo cronología",
                "protagonist_name": "Ari",
                "session_name": "Partida respaldo cronología",
                "location": "Puerto",
                "day": 1,
                "minute_of_day": 480,
            },
        )
        assert started.status_code == 200, started.text
        world_id = started.json()["world_id"]
        session_id = started.json()["session_id"]
        created = client.post(
            f"/api/worlds/{world_id}/timeline",
            json={
                "external_uid": "backup-eruption",
                "title": "Erupción",
                "description": "El volcán entra en erupción.",
                "scheduled_day": 1,
                "scheduled_minute": 540,
                "location": "Montañas",
            },
        )
        assert created.status_code == 200, created.text

        backup = client.post(f"/api/sessions/{session_id}/backup", json={})
        assert backup.status_code == 200, backup.text
        backup_data = backup.json()
        with sqlite3.connect(backup_data["path"]) as backup_db:
            assert backup_db.execute(
                "SELECT COUNT(*) FROM session_timeline_events WHERE session_id=?",
                (session_id,),
            ).fetchone()[0] == 0

        # Simulate reaching the event after the backup has been created.
        with database.transaction() as conn:
            conn.execute(
                "UPDATE sessions SET day=1,minute_of_day=540 WHERE id=?",
                (session_id,),
            )
            fired = main_module.fire_due_world_events(conn, session_id, 480, 540)
            assert [event["external_uid"] for event in fired] == ["backup-eruption"]
        with database.connection() as conn:
            assert conn.execute(
                "SELECT COUNT(*) FROM session_timeline_events WHERE session_id=?",
                (session_id,),
            ).fetchone()[0] == 1

        restored = client.post(
            f"/api/sessions/{session_id}/restore",
            json={"backup_name": backup_data["backup_name"], "confirmation": "RESTAURAR"},
        )
        assert restored.status_code == 200, restored.text
        assert restored.json()["state"]["state"]["time_label"].endswith("08:00")
        with database.connection() as conn:
            ledger_count = conn.execute(
                "SELECT COUNT(*) FROM session_timeline_events WHERE session_id=?",
                (session_id,),
            ).fetchone()[0]
        assert ledger_count == 0


def test_restore_rejects_backup_when_world_timeline_definition_changed():
    with TestClient(app) as client:
        started = client.post(
            "/api/worlds/start",
            json={
                "name": "Mundo firma cronológica",
                "protagonist_name": "Ari",
                "session_name": "Partida firma cronológica",
                "location": "Puerto",
                "day": 1,
                "minute_of_day": 480,
            },
        )
        assert started.status_code == 200, started.text
        world_id = started.json()["world_id"]
        session_id = started.json()["session_id"]
        created = client.post(
            f"/api/worlds/{world_id}/timeline",
            json={
                "external_uid": "backup-signature",
                "title": "Festival",
                "description": "Comienza el festival.",
                "scheduled_day": 5,
                "scheduled_minute": 600,
            },
        )
        assert created.status_code == 200, created.text
        event_id = created.json()["id"]
        backup = client.post(f"/api/sessions/{session_id}/backup", json={})
        assert backup.status_code == 200, backup.text

        changed = client.patch(
            f"/api/worlds/{world_id}/timeline/{event_id}",
            json={"title": "Festival cancelado"},
        )
        assert changed.status_code == 200, changed.text

        restore = client.post(
            f"/api/sessions/{session_id}/restore",
            json={"backup_name": backup.json()["backup_name"], "confirmation": "RESTAURAR"},
        )
        assert restore.status_code == 409, restore.text
        assert "cronología" in restore.json()["detail"].casefold()
        listing = client.get(f"/api/worlds/{world_id}/timeline").json()
        assert next(row for row in listing if row["id"] == event_id)["title"] == "Festival cancelado"


def test_restore_accepts_legacy_backup_without_world_timeline_tables():
    import sqlite3

    with TestClient(app) as client:
        started = client.post(
            "/api/worlds/start",
            json={
                "name": "Mundo copia antigua",
                "protagonist_name": "Ari",
                "session_name": "Partida copia antigua",
                "location": "Aldea",
                "day": 1,
                "minute_of_day": 480,
            },
        )
        assert started.status_code == 200, started.text
        session_id = started.json()["session_id"]
        backup = client.post(f"/api/sessions/{session_id}/backup", json={})
        assert backup.status_code == 200, backup.text
        backup_data = backup.json()

        # Model a pre-timeline SQLite backup by removing both tables introduced by PR #21.
        with sqlite3.connect(backup_data["path"]) as old_db:
            old_db.execute("PRAGMA foreign_keys=OFF")
            old_db.execute("DROP TABLE session_timeline_events")
            old_db.execute("DROP TABLE world_timeline_events")
            old_db.commit()

        with database.transaction() as conn:
            conn.execute(
                "UPDATE sessions SET day=2,minute_of_day=600 WHERE id=?",
                (session_id,),
            )
        restored = client.post(
            f"/api/sessions/{session_id}/restore",
            json={"backup_name": backup_data["backup_name"], "confirmation": "RESTAURAR"},
        )
        assert restored.status_code == 200, restored.text
        assert restored.json()["state"]["state"]["time_label"].endswith("08:00")
        with database.connection() as conn:
            assert conn.execute(
                "SELECT COUNT(*) FROM session_timeline_events WHERE session_id=?",
                (session_id,),
            ).fetchone()[0] == 0




def test_restore_rejects_backup_with_only_one_world_timeline_table():
    import sqlite3

    with TestClient(app) as client:
        started = client.post(
            "/api/worlds/start",
            json={
                "name": "Mundo copia incompleta",
                "protagonist_name": "Ari",
                "session_name": "Partida copia incompleta",
                "location": "Puerto",
                "day": 1,
                "minute_of_day": 480,
            },
        )
        assert started.status_code == 200, started.text
        world_id = started.json()["world_id"]
        session_id = started.json()["session_id"]
        event = client.post(
            f"/api/worlds/{world_id}/timeline",
            json={
                "external_uid": "partial-backup-event",
                "title": "Suceso programado",
                "description": "Suceso de prueba.",
                "scheduled_day": 4,
                "scheduled_minute": 500,
            },
        )
        assert event.status_code == 200, event.text
        backup = client.post(f"/api/sessions/{session_id}/backup", json={})
        assert backup.status_code == 200, backup.text

        # A partial migration cannot be mistaken for a genuine pre-feature backup.
        with sqlite3.connect(backup.json()["path"]) as backup_db:
            backup_db.execute("PRAGMA foreign_keys=OFF")
            backup_db.execute("DROP TABLE session_timeline_events")
            backup_db.commit()

        with database.transaction() as conn:
            conn.execute(
                "UPDATE sessions SET day=2,minute_of_day=700 WHERE id=?",
                (session_id,),
            )
        rejected = client.post(
            f"/api/sessions/{session_id}/restore",
            json={"backup_name": backup.json()["backup_name"], "confirmation": "RESTAURAR"},
        )
        assert rejected.status_code == 422, rejected.text
        assert "esquema de cronología incompleto" in rejected.json()["detail"].casefold()
        with database.connection() as conn:
            clock = conn.execute(
                "SELECT day,minute_of_day FROM sessions WHERE id=?",
                (session_id,),
            ).fetchone()
            assert (clock["day"], clock["minute_of_day"]) == (2, 700)
            assert conn.execute(
                "SELECT COUNT(*) FROM world_timeline_events WHERE world_id=?",
                (world_id,),
            ).fetchone()[0] == 1



def test_travel_api_persists_region_and_executes_one_step():
    with TestClient(app) as client:
        seed = client.post("/api/demo/seed", json={})
        assert seed.status_code == 200, seed.text
        world_id = seed.json()["world_id"]
        session_id = seed.json()["session_id"]
        region_config = {
            "schema_version": 1,
            "cell_size_m": 100,
            "max_route_nodes": 10000,
            "areas": [],
            "terrain_zones": [],
            "obstacles": [],
            "roads": [],
            "points_of_interest": [
                {
                    "point_id": "north-shrine",
                    "name": "Santuario del Norte",
                    "x_m": 500,
                    "y_m": 300,
                    "icon": "⛩️",
                    "category": "landmark",
                    "description": "Marcador de ejemplo para verificar persistencia.",
                }
            ],
            "walkable_bounds": None,
        }

        saved_region = client.put(
            f"/api/worlds/{world_id}/map/regions/forest",
            json={"config": region_config},
        )
        assert saved_region.status_code == 200, saved_region.text
        loaded_region = client.get(
            f"/api/worlds/{world_id}/map/regions/forest"
        )
        assert loaded_region.status_code == 200
        assert loaded_region.json()["config"]["cell_size_m"] == 100
        assert loaded_region.json()["config"]["points_of_interest"] == region_config["points_of_interest"]

        planned = client.post(
            f"/api/sessions/{session_id}/travel/plan",
            json={
                "region_id": "forest",
                "destination_x_m": 300,
                "destination_y_m": 0,
                "destination_label": "Claro del Este",
            },
        )
        assert planned.status_code == 200, planned.text
        assert planned.json()["status"] == "running"

        step = client.post(
            f"/api/sessions/{session_id}/travel/step",
            json={"request_id": "api-travel-step-0001"},
        )
        assert step.status_code == 200, step.text
        assert step.json()["travel"]["status"] == "completed"
        assert step.json()["segment"]["to"] == [300.0, 0.0]

        state = client.get(f"/api/sessions/{session_id}/travel")
        assert state.status_code == 200
        assert state.json()["current_position"] == {"x_m": 300.0, "y_m": 0.0}
        assert state.json()["clock"]["minute_of_day"] == 484

        map_state = client.get(
            f"/api/sessions/{session_id}/map/regions/forest/state"
        )
        assert map_state.status_code == 200, map_state.text
        assert map_state.json()["position"] == [300.0, 0.0]
        assert map_state.json()["discovered_cells"]




def test_behavior_profiles_are_saved_per_entity_and_rank_different_actions():
    with TestClient(app) as client:
        seeded = client.post("/api/demo/seed", json={})
        assert seeded.status_code == 200, seeded.text
        world_id = seeded.json()["world_id"]
        session_id = seeded.json()["session_id"]
        maelis_id = f"{world_id}:maelis-orven"
        brina_id = f"{world_id}:brina-solcor"

        maelis_profile = {
            "traits": {"curiosity": 95, "analytical": 90},
            "needs": {"fatigue": 10, "hunger": None},
            "goals": [{
                "goal_id": "compare-evidence",
                "priority": 90,
                "tags": ["investigate", "evidence"],
                "status": "active",
            }],
            "focus": {"kind": "knowledge", "target_id": "unknown-mark", "salience": 90},
            "capabilities": ["investigate", "study"],
            "emotions": [],
            "resources": {},
        }
        brina_profile = {
            "traits": {"caution": 95, "risk_tolerance": 5, "discipline": 75},
            "needs": {"fatigue": 20},
            "goals": [{
                "goal_id": "keep-group-safe",
                "priority": 85,
                "tags": ["safety", "retreat"],
                "status": "active",
            }],
            "focus": {"kind": "threat", "target_id": "unknown-noise", "salience": 90},
            "capabilities": ["guard", "protect"],
            "emotions": [{
                "kind": "fear",
                "intensity": 75,
                "decay_per_hour": 5,
                "target_id": "",
                "source_event_id": "noise-heard-1",
            }],
            "resources": {},
        }

        saved_maelis = client.put(
            f"/api/sessions/{session_id}/entities/{maelis_id}/behavior",
            json={"profile": maelis_profile},
        )
        assert saved_maelis.status_code == 200, saved_maelis.text
        saved_brina = client.put(
            f"/api/sessions/{session_id}/entities/{brina_id}/behavior",
            json={"profile": brina_profile},
        )
        assert saved_brina.status_code == 200, saved_brina.text

        maelis_preview = client.post(
            f"/api/sessions/{session_id}/entities/{maelis_id}/behavior/preview",
            json={
                "context": {"available_minutes": 60},
                "focus_candidates": [
                    {"kind": "place", "target_id": "evidence-site", "salience": 10, "tags": ["investigate"]},
                    {"kind": "entity", "target_id": brina_id, "salience": 20, "tags": ["social"]},
                ],
                "limit": 10,
            },
        )
        brina_preview = client.post(
            f"/api/sessions/{session_id}/entities/{brina_id}/behavior/preview",
            json={"context": {"available_minutes": 60}, "limit": 10},
        )
        assert maelis_preview.status_code == 200, maelis_preview.text
        assert brina_preview.status_code == 200, brina_preview.text
        assert maelis_preview.json()["actions"][0]["action_id"] == "investigate"
        assert brina_preview.json()["actions"][0]["action_id"] == "guard"
        assert maelis_preview.json()["focus_candidates"][0]["target_id"] == "evidence-site"
        assert maelis_preview.json()["side_effects_applied"] is False
        assert brina_preview.json()["side_effects_applied"] is False

        loaded = client.get(
            f"/api/sessions/{session_id}/entities/{maelis_id}/behavior"
        )
        assert loaded.status_code == 200, loaded.text
        assert loaded.json()["configured"] is True
        assert loaded.json()["profile"]["needs"]["hunger"] is None


def test_behavior_catalog_is_world_scoped_and_defaults_are_composed():
    with TestClient(app) as client:
        seeded = client.post("/api/demo/seed", json={})
        world_id = seeded.json()["world_id"]
        catalog = {
            "schema_version": 1,
            "actions": [{
                "action_id": "repair_armor",
                "category": "craft",
                "base_priority": 4,
                "tags": ["repair", "equipment"],
                "required_capabilities": ["smithing"],
                "duration_minutes": 30,
                "risk_level": 0,
            }],
            "patterns": [{
                "pattern_id": "care_for_equipment",
                "bonus": 6,
                "action_ids": ["repair_armor"],
                "required_traits": {"discipline": 60},
            }],
        }
        saved = client.put(
            f"/api/worlds/{world_id}/behavior/catalog",
            json=catalog,
        )
        assert saved.status_code == 200, saved.text
        result = saved.json()
        assert result["default_action_count"] >= 25
        assert result["default_pattern_count"] >= 20
        assert result["custom_action_count"] == 1
        assert result["custom_pattern_count"] == 1
        assert "repair_armor" in {item["action_id"] for item in result["actions"]}

        loaded = client.get(f"/api/worlds/{world_id}/behavior/catalog")
        assert loaded.status_code == 200, loaded.text
        assert loaded.json()["custom_action_count"] == 1


def test_behavior_relationships_are_loaded_from_directed_sqlite_state():
    with TestClient(app) as client:
        seeded = client.post("/api/demo/seed", json={})
        world_id = seeded.json()["world_id"]
        session_id = seeded.json()["session_id"]
        maelis_id = f"{world_id}:maelis-orven"
        brina_id = f"{world_id}:brina-solcor"

        with database.transaction() as conn:
            conn.execute(
                "INSERT INTO relationships(id,session_id,from_entity_id,to_entity_id,axis,value,reason) "
                "VALUES(?,?,?,?,?,?,?)",
                ("relation-maelis-brina", session_id, maelis_id, brina_id, "trust", 82, "Actos observados."),
            )
            conn.execute(
                "INSERT INTO relationships(id,session_id,from_entity_id,to_entity_id,axis,value,reason) "
                "VALUES(?,?,?,?,?,?,?)",
                ("relation-brina-maelis", session_id, brina_id, maelis_id, "trust", 25, "Dirección opuesta."),
            )

        saved = client.put(
            f"/api/sessions/{session_id}/entities/{maelis_id}/behavior",
            json={"profile": {"traits": {}, "needs": {}, "emotions": [], "goals": [], "capabilities": [], "resources": {}}},
        )
        assert saved.status_code == 200, saved.text
        assert saved.json()["profile"]["relationships"][brina_id]["trust"] == 82

        reverse = client.put(
            f"/api/sessions/{session_id}/entities/{brina_id}/behavior",
            json={"profile": {"traits": {}, "needs": {}, "emotions": [], "goals": [], "capabilities": [], "resources": {}}},
        )
        assert reverse.status_code == 200, reverse.text
        assert reverse.json()["profile"]["relationships"][maelis_id]["trust"] == 25


def test_behavior_profiles_are_included_in_session_backup_and_restore():
    with TestClient(app) as client:
        seeded = client.post("/api/demo/seed", json={})
        world_id = seeded.json()["world_id"]
        session_id = seeded.json()["session_id"]
        maelis_id = f"{world_id}:maelis-orven"
        profile = {
            "traits": {"curiosity": 80},
            "needs": {"fatigue": 20},
            "emotions": [{"kind": "curiosity", "intensity": 65, "source_event_id": "clue-1"}],
            "goals": [],
            "capabilities": ["study"],
            "resources": {},
        }
        saved = client.put(
            f"/api/sessions/{session_id}/entities/{maelis_id}/behavior",
            json={"profile": profile},
        )
        assert saved.status_code == 200, saved.text

        backup = client.post(f"/api/sessions/{session_id}/backup", json={})
        assert backup.status_code == 200, backup.text
        changed = client.put(
            f"/api/sessions/{session_id}/entities/{maelis_id}/behavior",
            json={"profile": {"traits": {"curiosity": 10}}},
        )
        assert changed.status_code == 200, changed.text

        restored = client.post(
            f"/api/sessions/{session_id}/restore",
            json={"backup_name": backup.json()["backup_name"], "confirmation": "RESTAURAR"},
        )
        assert restored.status_code == 200, restored.text
        loaded = client.get(
            f"/api/sessions/{session_id}/entities/{maelis_id}/behavior"
        )
        assert loaded.status_code == 200, loaded.text
        assert loaded.json()["profile"]["traits"]["curiosity"] == 80
        assert loaded.json()["profile"]["emotions"][0]["source_event_id"] == "clue-1"


def test_behavior_engine_refuses_to_choose_player_character_actions():
    with TestClient(app) as client:
        seeded = client.post("/api/demo/seed", json={})
        world_id = seeded.json()["world_id"]
        session_id = seeded.json()["session_id"]
        protagonist_id = f"{world_id}:protagonista"
        saved = client.put(
            f"/api/sessions/{session_id}/entities/{protagonist_id}/behavior",
            json={"profile": {"traits": {"courage": 100}}},
        )
        assert saved.status_code == 200, saved.text
        preview = client.post(
            f"/api/sessions/{session_id}/entities/{protagonist_id}/behavior/preview",
            json={"context": {}},
        )
        assert preview.status_code == 404
        assert "bajo control del usuario" in preview.json()["detail"]


def test_behavior_profile_rejects_entities_from_another_world():
    with TestClient(app) as client:
        seeded = client.post("/api/demo/seed", json={})
        session_id = seeded.json()["session_id"]
        response = client.put(
            f"/api/sessions/{session_id}/entities/not-in-this-world/behavior",
            json={"profile": {"traits": {"curiosity": 50}}},
        )
        assert response.status_code == 404


def test_behavior_profile_validation_rejects_out_of_range_traits():
    with TestClient(app) as client:
        seeded = client.post("/api/demo/seed", json={})
        world_id = seeded.json()["world_id"]
        session_id = seeded.json()["session_id"]
        entity_id = f"{world_id}:maelis-orven"
        response = client.put(
            f"/api/sessions/{session_id}/entities/{entity_id}/behavior",
            json={"profile": {"traits": {"curiosity": 101}}},
        )
        assert response.status_code == 422


def test_npc_agenda_runs_only_after_world_time_advances_and_is_idempotent():
    with TestClient(app) as client:
        seeded = client.post("/api/demo/seed", json={}).json()
        world_id, session_id = seeded["world_id"], seeded["session_id"]
        maelis_id = f"{world_id}:maelis-orven"
        profile = {
            "traits": {"curiosity": 80},
            "needs": {"fatigue": 60, "thirst": None},
            "emotions": [{
                "kind": "worry", "intensity": 60, "decay_per_hour": 6,
                "target_id": "", "source_event_id": "noise-before-agenda",
            }],
            "goals": [{
                "goal_id": "study-the-mark", "priority": 80,
                "tags": ["investigate"], "status": "active",
            }],
            "focus": {"kind": "knowledge", "target_id": "old-clue", "salience": 50},
            "capabilities": ["investigate"],
            "resources": {},
        }
        saved_profile = client.put(
            f"/api/sessions/{session_id}/entities/{maelis_id}/behavior",
            json={"profile": profile},
        )
        assert saved_profile.status_code == 200, saved_profile.text

        catalog = {
            "schema_version": 1,
            "actions": [{
                "action_id": "field_research",
                "category": "research",
                "base_priority": 20,
                "tags": ["investigate", "evidence"],
                "required_capabilities": ["investigate"],
                "duration_minutes": 20,
                "risk_level": 0,
                "effects": {
                    "need_deltas": {"fatigue": -10, "thirst": -15},
                    "emotions": [{
                        "kind": "satisfaction", "intensity": 25, "decay_per_hour": 2,
                        "target_id": "",
                    }],
                    "goal_updates": [{"goal_id": "study-the-mark", "status": "completed"}],
                    "focus": {
                        "kind": "knowledge", "target_id": "new-evidence",
                        "salience": 90, "tags": ["discovery"],
                    },
                },
            }],
            "patterns": [],
        }
        saved_catalog = client.put(
            f"/api/worlds/{world_id}/behavior/catalog", json=catalog
        )
        assert saved_catalog.status_code == 200, saved_catalog.text

        request = {
            "request_id": "maelis-research-0001",
            "action_id": "field_research",
            "scheduled_day": 1,
            "scheduled_minute": 480,
            "priority": 80,
        }
        scheduled = client.post(
            f"/api/sessions/{session_id}/entities/{maelis_id}/agendas",
            json=request,
        )
        assert scheduled.status_code == 200, scheduled.text
        agenda = scheduled.json()
        assert agenda["status"] == "scheduled"
        assert agenda["duration_minutes"] == 20
        assert agenda["scheduled_total_minutes"] == 480

        # Scheduling records intent only; the game clock and profile are unchanged.
        state = client.get(f"/api/sessions/{session_id}/state").json()
        assert state["state"]["time_label"].endswith("08:00")
        before = client.get(
            f"/api/sessions/{session_id}/entities/{maelis_id}/behavior"
        ).json()["profile"]
        assert before["needs"]["fatigue"] == 60

        duplicate = client.post(
            f"/api/sessions/{session_id}/entities/{maelis_id}/agendas",
            json=request,
        )
        assert duplicate.status_code == 200, duplicate.text
        assert duplicate.json()["duplicate_request"] is True
        assert duplicate.json()["agenda_id"] == agenda["agenda_id"]

        with database.transaction() as conn:
            conn.execute(
                "UPDATE sessions SET day=1,minute_of_day=490 WHERE id=?", (session_id,)
            )
            partial = tick_behavior_runtime(conn, session_id, 480, 490)
        assert partial["started"] == 1
        assert partial["completed"] == 0
        running = client.get(
            f"/api/sessions/{session_id}/agendas", params={"entity_id": maelis_id}
        ).json()
        assert running[0]["status"] == "running"

        with database.transaction() as conn:
            conn.execute(
                "UPDATE sessions SET day=1,minute_of_day=500 WHERE id=?", (session_id,)
            )
            completed = tick_behavior_runtime(conn, session_id, 490, 500)
        assert completed["completed"] == 1
        assert completed["blocked"] == 0

        after = client.get(
            f"/api/sessions/{session_id}/entities/{maelis_id}/behavior"
        ).json()["profile"]
        assert after["needs"]["fatigue"] == 50
        # Unknown needs stay unknown even when an action has a configured delta.
        assert after["needs"]["thirst"] is None
        assert after["goals"][0]["status"] == "completed"
        assert after["focus"]["target_id"] == "new-evidence"
        emotion = next(item for item in after["emotions"] if item["kind"] == "satisfaction")
        assert emotion["source_event_id"]

        with database.connection() as conn:
            executions = conn.execute(
                "SELECT COUNT(*) AS n FROM behavior_action_executions "
                "WHERE session_id=? AND agenda_id=?",
                (session_id, agenda["agenda_id"]),
            ).fetchone()["n"]
            event = conn.execute(
                "SELECT id FROM events WHERE id=?", (emotion["source_event_id"],)
            ).fetchone()
        assert executions == 1
        assert event is not None

        # Reprocessing a later clock interval cannot apply the same agenda twice.
        with database.transaction() as conn:
            conn.execute(
                "UPDATE sessions SET day=1,minute_of_day=510 WHERE id=?", (session_id,)
            )
            repeated = tick_behavior_runtime(conn, session_id, 500, 510)
        assert repeated["completed"] == 0
        with database.connection() as conn:
            executions_after_retry = conn.execute(
                "SELECT COUNT(*) AS n FROM behavior_action_executions "
                "WHERE session_id=? AND agenda_id=?",
                (session_id, agenda["agenda_id"]),
            ).fetchone()["n"]
        assert executions_after_retry == 1


def test_npc_agenda_rejects_overlaps_resource_costs_and_player_control():
    with TestClient(app) as client:
        seeded = client.post("/api/demo/seed", json={}).json()
        world_id, session_id = seeded["world_id"], seeded["session_id"]
        maelis_id = f"{world_id}:maelis-orven"
        protagonist_id = f"{world_id}:protagonista"
        profile = {
            "traits": {"curiosity": 80},
            "needs": {},
            "emotions": [],
            "goals": [],
            "capabilities": ["investigate", "repair"],
            "resources": {"materials": 5},
        }
        saved = client.put(
            f"/api/sessions/{session_id}/entities/{maelis_id}/behavior",
            json={"profile": profile},
        )
        assert saved.status_code == 200, saved.text
        catalog = {
            "schema_version": 1,
            "actions": [
                {
                    "action_id": "field_research",
                    "category": "research",
                    "duration_minutes": 30,
                    "required_capabilities": ["investigate"],
                },
                {
                    "action_id": "repair_equipment",
                    "category": "craft",
                    "duration_minutes": 30,
                    "required_capabilities": ["repair"],
                    "resource_costs": {"materials": 1},
                },
            ],
            "patterns": [],
        }
        response = client.put(f"/api/worlds/{world_id}/behavior/catalog", json=catalog)
        assert response.status_code == 200, response.text

        first = client.post(
            f"/api/sessions/{session_id}/entities/{maelis_id}/agendas",
            json={
                "request_id": "agenda-overlap-0001",
                "action_id": "field_research",
                "scheduled_day": 1,
                "scheduled_minute": 480,
            },
        )
        assert first.status_code == 200, first.text
        overlap = client.post(
            f"/api/sessions/{session_id}/entities/{maelis_id}/agendas",
            json={
                "request_id": "agenda-overlap-0002",
                "action_id": "field_research",
                "scheduled_day": 1,
                "scheduled_minute": 500,
            },
        )
        assert overlap.status_code == 409
        resource_cost = client.post(
            f"/api/sessions/{session_id}/entities/{maelis_id}/agendas",
            json={
                "request_id": "agenda-resource-0001",
                "action_id": "repair_equipment",
                "scheduled_day": 1,
                "scheduled_minute": 520,
            },
        )
        assert resource_cost.status_code == 422
        player_agenda = client.post(
            f"/api/sessions/{session_id}/entities/{protagonist_id}/agendas",
            json={
                "request_id": "agenda-player-0001",
                "action_id": "field_research",
                "scheduled_day": 1,
                "scheduled_minute": 520,
            },
        )
        assert player_agenda.status_code == 409
        state = client.get(f"/api/sessions/{session_id}/state").json()
        assert state["state"]["time_label"].endswith("08:00")


def test_npc_agendas_are_included_in_backup_and_restore():
    with TestClient(app) as client:
        seeded = client.post("/api/demo/seed", json={}).json()
        world_id, session_id = seeded["world_id"], seeded["session_id"]
        maelis_id = f"{world_id}:maelis-orven"
        profile = {
            "traits": {"curiosity": 70},
            "needs": {},
            "emotions": [],
            "goals": [],
            "capabilities": ["investigate"],
            "resources": {},
        }
        saved = client.put(
            f"/api/sessions/{session_id}/entities/{maelis_id}/behavior",
            json={"profile": profile},
        )
        assert saved.status_code == 200, saved.text
        catalog = {
            "schema_version": 1,
            "actions": [{
                "action_id": "field_research",
                "category": "research",
                "duration_minutes": 25,
                "required_capabilities": ["investigate"],
            }],
            "patterns": [],
        }
        assert client.put(
            f"/api/worlds/{world_id}/behavior/catalog", json=catalog
        ).status_code == 200
        scheduled = client.post(
            f"/api/sessions/{session_id}/entities/{maelis_id}/agendas",
            json={
                "request_id": "agenda-backup-0001",
                "action_id": "field_research",
                "scheduled_day": 1,
                "scheduled_minute": 490,
            },
        )
        assert scheduled.status_code == 200, scheduled.text
        agenda_id = scheduled.json()["agenda_id"]

        backup = client.post(f"/api/sessions/{session_id}/backup", json={})
        assert backup.status_code == 200, backup.text
        cancelled = client.delete(f"/api/sessions/{session_id}/agendas/{agenda_id}")
        assert cancelled.status_code == 200, cancelled.text
        assert cancelled.json()["status"] == "cancelled"

        restored = client.post(
            f"/api/sessions/{session_id}/restore",
            json={
                "backup_name": backup.json()["backup_name"],
                "confirmation": "RESTAURAR",
            },
        )
        assert restored.status_code == 200, restored.text
        agendas = client.get(
            f"/api/sessions/{session_id}/agendas", params={"entity_id": maelis_id}
        )
        assert agendas.status_code == 200, agendas.text
        assert len(agendas.json()) == 1
        assert agendas.json()[0]["agenda_id"] == agenda_id
        assert agendas.json()[0]["status"] == "scheduled"




def test_clock_tick_plans_one_safe_autonomous_activity_and_avoids_immediate_repetition():
    with TestClient(app) as client:
        seeded = client.post("/api/demo/seed", json={}).json()
        world_id, session_id = seeded["world_id"], seeded["session_id"]
        maelis_id = f"{world_id}:maelis-orven"

        profile = {
            "traits": {"curiosity": 80, "analytical": 70},
            "needs": {"fatigue": 20},
            "emotions": [],
            "goals": [{
                "goal_id": "document-anomaly",
                "priority": 75,
                "tags": ["research", "evidence"],
                "status": "active",
            }],
            "capabilities": ["investigate"],
            "resources": {},
        }
        saved = client.put(
            f"/api/sessions/{session_id}/entities/{maelis_id}/behavior",
            json={"profile": profile},
        )
        assert saved.status_code == 200, saved.text

        catalog = {
            "schema_version": 1,
            "actions": [{
                "action_id": "field_research",
                "category": "research",
                "base_priority": 10,
                "tags": ["research", "evidence"],
                "required_capabilities": ["investigate"],
                "duration_minutes": 30,
                "autonomous_allowed": True,
                "effects": {},
            }],
            "patterns": [],
        }
        catalog_response = client.put(
            f"/api/worlds/{world_id}/behavior/catalog", json=catalog
        )
        assert catalog_response.status_code == 200, catalog_response.text

        with database.transaction() as conn:
            conn.execute(
                "UPDATE sessions SET day=1,minute_of_day=481 WHERE id=?", (session_id,)
            )
            first_tick = tick_behavior_runtime(conn, session_id, 480, 481)
        assert first_tick["planned"] == 1

        agendas = client.get(
            f"/api/sessions/{session_id}/agendas", params={"entity_id": maelis_id}
        )
        assert agendas.status_code == 200, agendas.text
        assert len(agendas.json()) == 1
        agenda = agendas.json()[0]
        assert agenda["action_id"] == "field_research"
        assert agenda["status"] == "scheduled"
        assert agenda["scheduled_total_minutes"] == 481
        assert agenda["context"]["_autonomous_plan"]["planner_version"] == 5

        # Reaching the scheduled end completes the task exactly once. The
        # planner does not repeat the same action immediately afterwards.
        with database.transaction() as conn:
            conn.execute(
                "UPDATE sessions SET day=1,minute_of_day=511 WHERE id=?", (session_id,)
            )
            second_tick = tick_behavior_runtime(conn, session_id, 481, 511)
        assert second_tick["completed"] == 1
        assert second_tick["planned"] == 0

        with database.connection() as conn:
            execution_count = conn.execute(
                "SELECT COUNT(*) AS n FROM behavior_action_executions "
                "WHERE session_id=? AND entity_id=? AND action_id='field_research'",
                (session_id, maelis_id),
            ).fetchone()["n"]
        assert execution_count == 1


def test_autonomous_planner_requires_explicit_opt_in_and_known_conditions():
    with TestClient(app) as client:
        seeded = client.post("/api/demo/seed", json={}).json()
        world_id, session_id = seeded["world_id"], seeded["session_id"]
        maelis_id = f"{world_id}:maelis-orven"

        profile = {
            "traits": {"curiosity": 80},
            "needs": {},
            "emotions": [],
            "goals": [],
            "capabilities": ["investigate"],
            "resources": {},
        }
        saved = client.put(
            f"/api/sessions/{session_id}/entities/{maelis_id}/behavior",
            json={"profile": profile},
        )
        assert saved.status_code == 200, saved.text

        catalog = {
            "schema_version": 1,
            "actions": [
                {
                    "action_id": "unapproved_research",
                    "category": "research",
                    "duration_minutes": 25,
                    "required_capabilities": ["investigate"],
                },
                {
                    "action_id": "sleep_when_safe",
                    "category": "recovery",
                    "duration_minutes": 60,
                    "required_conditions": {"safe_to_sleep": True},
                    "autonomous_allowed": True,
                },
            ],
            "patterns": [],
        }
        catalog_response = client.put(
            f"/api/worlds/{world_id}/behavior/catalog", json=catalog
        )
        assert catalog_response.status_code == 200, catalog_response.text

        with database.transaction() as conn:
            conn.execute(
                "UPDATE sessions SET day=1,minute_of_day=481 WHERE id=?", (session_id,)
            )
            tick = tick_behavior_runtime(conn, session_id, 480, 481)
        assert tick["planned"] == 0

        agendas = client.get(
            f"/api/sessions/{session_id}/agendas", params={"entity_id": maelis_id}
        )
        assert agendas.status_code == 200, agendas.text
        assert agendas.json() == []



def test_autonomous_planner_builds_multiple_non_overlapping_activities_for_the_day():
    with TestClient(app) as client:
        seeded = client.post("/api/demo/seed", json={}).json()
        world_id, session_id = seeded["world_id"], seeded["session_id"]
        maelis_id = f"{world_id}:maelis-orven"
        profile = {
            "traits": {"curiosity": 80, "discipline": 75},
            "needs": {"fatigue": 20},
            "emotions": [],
            "goals": [],
            "capabilities": ["investigate", "practice", "study"],
            "resources": {},
        }
        saved = client.put(
            f"/api/sessions/{session_id}/entities/{maelis_id}/behavior",
            json={"profile": profile},
        )
        assert saved.status_code == 200, saved.text

        catalog = {
            "schema_version": 1,
            "actions": [
                {
                    "action_id": "research_notes",
                    "category": "research",
                    "base_priority": 12,
                    "tags": ["research", "evidence"],
                    "required_capabilities": ["investigate"],
                    "duration_minutes": 40,
                    "autonomous_allowed": True,
                },
                {
                    "action_id": "practice_skill",
                    "category": "development",
                    "base_priority": 11,
                    "tags": ["training", "skill"],
                    "required_capabilities": ["practice"],
                    "duration_minutes": 35,
                    "autonomous_allowed": True,
                },
                {
                    "action_id": "study_records",
                    "category": "development",
                    "base_priority": 10,
                    "tags": ["study", "knowledge"],
                    "required_capabilities": ["study"],
                    "duration_minutes": 30,
                    "autonomous_allowed": True,
                },
            ],
            "patterns": [],
        }
        catalog_response = client.put(
            f"/api/worlds/{world_id}/behavior/catalog", json=catalog
        )
        assert catalog_response.status_code == 200, catalog_response.text

        with database.transaction() as conn:
            conn.execute(
                "UPDATE sessions SET day=1,minute_of_day=481 WHERE id=?", (session_id,)
            )
            tick = tick_behavior_runtime(conn, session_id, 480, 481)
        assert tick["planned"] == 3

        agendas = client.get(
            f"/api/sessions/{session_id}/agendas", params={"entity_id": maelis_id}
        ).json()
        automatic = [
            item for item in agendas
            if item["status"] == "scheduled" and item["context"].get("_autonomous_plan")
        ]
        assert len(automatic) == 3
        assert len({item["action_id"] for item in automatic}) == 3
        automatic.sort(key=lambda item: item["scheduled_total_minutes"])
        for previous, current in zip(automatic, automatic[1:]):
            previous_end = previous["scheduled_total_minutes"] + previous["duration_minutes"]
            assert previous_end <= current["scheduled_total_minutes"]
        assert all(item["context"]["_autonomous_plan"]["planner_version"] == 5 for item in automatic)
        assert all(item["scheduled_total_minutes"] + item["duration_minutes"] <= 1440 for item in automatic)


def test_autonomous_planner_replans_future_tasks_when_material_profile_changes():
    with TestClient(app) as client:
        seeded = client.post("/api/demo/seed", json={}).json()
        world_id, session_id = seeded["world_id"], seeded["session_id"]
        maelis_id = f"{world_id}:maelis-orven"

        def save_profile(curiosity, discipline):
            profile = {
                "traits": {"curiosity": curiosity, "discipline": discipline},
                "needs": {},
                "emotions": [],
                "goals": [],
                "capabilities": ["investigate", "practice"],
                "resources": {},
            }
            response = client.put(
                f"/api/sessions/{session_id}/entities/{maelis_id}/behavior",
                json={"profile": profile},
            )
            assert response.status_code == 200, response.text

        catalog = {
            "schema_version": 1,
            "actions": [
                {
                    "action_id": "investigate_archive",
                    "category": "research",
                    "base_priority": 0,
                    "tags": ["research"],
                    "required_capabilities": ["investigate"],
                    "trait_affinity": {"curiosity": 1},
                    "duration_minutes": 40,
                    "autonomous_allowed": True,
                },
                {
                    "action_id": "practice_form",
                    "category": "development",
                    "base_priority": 0,
                    "tags": ["training"],
                    "required_capabilities": ["practice"],
                    "trait_affinity": {"discipline": 1},
                    "duration_minutes": 40,
                    "autonomous_allowed": True,
                },
            ],
            "patterns": [],
        }
        catalog_response = client.put(
            f"/api/worlds/{world_id}/behavior/catalog", json=catalog
        )
        assert catalog_response.status_code == 200, catalog_response.text
        save_profile(100, 60)

        with database.transaction() as conn:
            conn.execute(
                "UPDATE sessions SET day=1,minute_of_day=481 WHERE id=?", (session_id,)
            )
            first_tick = tick_behavior_runtime(conn, session_id, 480, 481)
        assert first_tick["planned"] == 2

        before = client.get(
            f"/api/sessions/{session_id}/agendas", params={"entity_id": maelis_id}
        ).json()
        first_auto = [
            item for item in before
            if item["context"].get("_autonomous_plan")
            and item["status"] == "scheduled"
        ]
        assert {item["action_id"] for item in first_auto} == {
            "investigate_archive", "practice_form"
        }
        first_activity = next(item for item in first_auto if item["action_id"] == "investigate_archive")
        future_activity = next(item for item in first_auto if item["action_id"] == "practice_form")

        # The first task is started on a normal clock advance while the
        # second remains a future commitment.
        with database.transaction() as conn:
            conn.execute(
                "UPDATE sessions SET day=1,minute_of_day=482 WHERE id=?", (session_id,)
            )
            start_tick = tick_behavior_runtime(conn, session_id, 481, 482)
        assert start_tick["planned"] == 0

        save_profile(0, 100)
        with database.transaction() as conn:
            conn.execute(
                "UPDATE sessions SET day=1,minute_of_day=483 WHERE id=?", (session_id,)
            )
            second_tick = tick_behavior_runtime(conn, session_id, 482, 483)
        assert second_tick["planned"] == 1

        after = client.get(
            f"/api/sessions/{session_id}/agendas", params={"entity_id": maelis_id}
        ).json()
        running_activity = next(item for item in after if item["agenda_id"] == first_activity["agenda_id"])
        cancelled = next(item for item in after if item["agenda_id"] == future_activity["agenda_id"])
        replacement = [
            item for item in after
            if item["action_id"] == "practice_form" and item["status"] == "scheduled"
            and item["agenda_id"] != future_activity["agenda_id"]
        ]
        assert running_activity["status"] == "running"
        assert cancelled["status"] == "cancelled"
        assert cancelled["result"]["replanned"] is True
        assert len(replacement) == 1
        assert replacement[0]["scheduled_total_minutes"] == 531


def test_autonomous_planner_preserves_manual_commitments_and_rejects_reserved_context():
    with TestClient(app) as client:
        seeded = client.post("/api/demo/seed", json={}).json()
        world_id, session_id = seeded["world_id"], seeded["session_id"]
        maelis_id = f"{world_id}:maelis-orven"
        profile = {
            "traits": {"curiosity": 80},
            "needs": {},
            "emotions": [],
            "goals": [],
            "capabilities": ["investigate"],
            "resources": {},
        }
        assert client.put(
            f"/api/sessions/{session_id}/entities/{maelis_id}/behavior",
            json={"profile": profile},
        ).status_code == 200

        catalog = {
            "schema_version": 1,
            "actions": [
                {
                    "action_id": "short_research",
                    "category": "research",
                    "base_priority": 8,
                    "duration_minutes": 30,
                    "required_capabilities": ["investigate"],
                    "autonomous_allowed": True,
                },
                {
                    "action_id": "manual_commitment",
                    "category": "social",
                    "base_priority": 5,
                    "duration_minutes": 45,
                    "required_capabilities": ["investigate"],
                },
            ],
            "patterns": [],
        }
        assert client.put(
            f"/api/worlds/{world_id}/behavior/catalog", json=catalog
        ).status_code == 200

        manual = client.post(
            f"/api/sessions/{session_id}/entities/{maelis_id}/agendas",
            json={
                "request_id": "manual-commit-0001",
                "action_id": "manual_commitment",
                "scheduled_day": 1,
                "scheduled_minute": 540,
            },
        )
        assert manual.status_code == 200, manual.text

        spoofed = client.post(
            f"/api/sessions/{session_id}/entities/{maelis_id}/agendas",
            json={
                "request_id": "manual-spoof-0001",
                "action_id": "manual_commitment",
                "scheduled_day": 1,
                "scheduled_minute": 600,
                "context": {"_autonomous_plan": {"planner_version": 2}},
            },
        )
        assert spoofed.status_code == 422

        with database.transaction() as conn:
            conn.execute(
                "UPDATE sessions SET day=1,minute_of_day=481 WHERE id=?", (session_id,)
            )
            tick = tick_behavior_runtime(conn, session_id, 480, 481)

        agendas = client.get(
            f"/api/sessions/{session_id}/agendas", params={"entity_id": maelis_id}
        ).json()
        manual_item = next(item for item in agendas if item["agenda_id"] == manual.json()["agenda_id"])
        autos = [
            item for item in agendas
            if item["status"] == "scheduled" and item["context"].get("_autonomous_plan")
        ]
        assert manual_item["status"] == "scheduled"
        assert len(autos) >= 1
        for auto in autos:
            auto_start = auto["scheduled_total_minutes"]
            auto_end = auto_start + auto["duration_minutes"]
            manual_start = manual_item["scheduled_total_minutes"]
            manual_end = manual_start + manual_item["duration_minutes"]
            assert auto_end <= manual_start or auto_start >= manual_end



def test_autonomous_repeatable_actions_can_recur_with_daily_limit_and_breaks():
    with TestClient(app) as client:
        seeded = client.post("/api/demo/seed", json={}).json()
        world_id, session_id = seeded["world_id"], seeded["session_id"]
        brina_id = f"{world_id}:brina-solcor"
        profile = {
            "traits": {"discipline": 80, "caution": 70},
            "needs": {},
            "emotions": [],
            "goals": [],
            "capabilities": ["guard"],
            "resources": {},
        }
        saved = client.put(
            f"/api/sessions/{session_id}/entities/{brina_id}/behavior",
            json={"profile": profile},
        )
        assert saved.status_code == 200, saved.text
        catalog = {
            "schema_version": 1,
            "actions": [{
                "action_id": "perimeter_watch",
                "category": "safety",
                "base_priority": 12,
                "tags": ["safety", "watch"],
                "required_capabilities": ["guard"],
                "duration_minutes": 30,
                "risk_level": 10,
                "autonomous_allowed": True,
                "autonomous_repeatable": True,
            }],
            "patterns": [],
        }
        saved_catalog = client.put(
            f"/api/worlds/{world_id}/behavior/catalog", json=catalog
        )
        assert saved_catalog.status_code == 200, saved_catalog.text

        with database.transaction() as conn:
            conn.execute(
                "UPDATE sessions SET day=1,minute_of_day=481 WHERE id=?", (session_id,)
            )
            tick = tick_behavior_runtime(conn, session_id, 480, 481)
        assert tick["planned"] == 3

        agendas = client.get(
            f"/api/sessions/{session_id}/agendas", params={"entity_id": brina_id}
        ).json()
        automatic = [
            item for item in agendas
            if item["status"] == "scheduled" and item["context"].get("_autonomous_plan")
        ]
        assert len(automatic) == 3
        automatic.sort(key=lambda item: item["scheduled_total_minutes"])
        assert len({item["action_id"] for item in automatic}) == 1
        for previous, current in zip(automatic, automatic[1:]):
            previous_end = previous["scheduled_total_minutes"] + previous["duration_minutes"]
            assert current["scheduled_total_minutes"] >= previous_end + 10


def test_autonomous_planner_excludes_high_risk_movement_and_resource_actions():
    with TestClient(app) as client:
        seeded = client.post("/api/demo/seed", json={}).json()
        world_id, session_id = seeded["world_id"], seeded["session_id"]
        maelis_id = f"{world_id}:maelis-orven"
        profile = {
            "traits": {"curiosity": 90},
            "needs": {},
            "emotions": [],
            "goals": [],
            "capabilities": ["investigate", "travel", "repair"],
            "resources": {"materials": 10},
        }
        assert client.put(
            f"/api/sessions/{session_id}/entities/{maelis_id}/behavior",
            json={"profile": profile},
        ).status_code == 200

        catalog = {
            "schema_version": 1,
            "actions": [
                {
                    "action_id": "dangerous_scouting",
                    "category": "research",
                    "base_priority": 30,
                    "required_capabilities": ["investigate"],
                    "duration_minutes": 30,
                    "risk_level": 45,
                    "autonomous_allowed": True,
                },
                {
                    "action_id": "unvalidated_trip",
                    "category": "movement",
                    "base_priority": 25,
                    "required_capabilities": ["travel"],
                    "duration_minutes": 30,
                    "autonomous_allowed": True,
                },
                {
                    "action_id": "costly_repair",
                    "category": "craft",
                    "base_priority": 20,
                    "required_capabilities": ["repair"],
                    "duration_minutes": 30,
                    "resource_costs": {"materials": 1},
                    "autonomous_allowed": True,
                },
            ],
            "patterns": [],
        }
        catalog_response = client.put(
            f"/api/worlds/{world_id}/behavior/catalog", json=catalog
        )
        assert catalog_response.status_code == 200, catalog_response.text
        with database.transaction() as conn:
            conn.execute(
                "UPDATE sessions SET day=1,minute_of_day=481 WHERE id=?", (session_id,)
            )
            tick = tick_behavior_runtime(conn, session_id, 480, 481)
        assert tick["planned"] == 0
        agendas = client.get(
            f"/api/sessions/{session_id}/agendas", params={"entity_id": maelis_id}
        ).json()
        assert agendas == []



def test_autonomous_task_is_blocked_when_profile_changes_before_it_starts():
    with TestClient(app) as client:
        seeded = client.post("/api/demo/seed", json={}).json()
        world_id, session_id = seeded["world_id"], seeded["session_id"]
        maelis_id = f"{world_id}:maelis-orven"

        def save_profile(curiosity, discipline):
            profile = {
                "traits": {"curiosity": curiosity, "discipline": discipline},
                "needs": {"fatigue": 50},
                "emotions": [],
                "goals": [],
                "capabilities": ["investigate", "practice"],
                "resources": {},
            }
            result = client.put(
                f"/api/sessions/{session_id}/entities/{maelis_id}/behavior",
                json={"profile": profile},
            )
            assert result.status_code == 200, result.text

        catalog = {
            "schema_version": 1,
            "actions": [
                {
                    "action_id": "research_before_change",
                    "category": "research",
                    "base_priority": 0,
                    "tags": ["research"],
                    "required_capabilities": ["investigate"],
                    "trait_affinity": {"curiosity": 1},
                    "duration_minutes": 40,
                    "autonomous_allowed": True,
                    "effects": {"need_deltas": {"fatigue": -20}},
                },
                {
                    "action_id": "practice_after_change",
                    "category": "development",
                    "base_priority": 0,
                    "tags": ["training"],
                    "required_capabilities": ["practice"],
                    "trait_affinity": {"discipline": 1},
                    "duration_minutes": 40,
                    "autonomous_allowed": True,
                },
            ],
            "patterns": [],
        }
        assert client.put(
            f"/api/worlds/{world_id}/behavior/catalog", json=catalog
        ).status_code == 200
        save_profile(100, 0)

        with database.transaction() as conn:
            conn.execute(
                "UPDATE sessions SET day=1,minute_of_day=481 WHERE id=?", (session_id,)
            )
            first_tick = tick_behavior_runtime(conn, session_id, 480, 481)
        assert first_tick["planned"] == 1

        before = client.get(
            f"/api/sessions/{session_id}/agendas", params={"entity_id": maelis_id}
        ).json()
        old_task = next(
            item for item in before
            if item["action_id"] == "research_before_change"
            and item["context"].get("_autonomous_plan")
        )

        save_profile(0, 100)
        with database.transaction() as conn:
            conn.execute(
                "UPDATE sessions SET day=1,minute_of_day=482 WHERE id=?", (session_id,)
            )
            second_tick = tick_behavior_runtime(conn, session_id, 481, 482)
        assert second_tick["blocked"] == 1
        assert second_tick["planned"] == 1

        after = client.get(
            f"/api/sessions/{session_id}/agendas", params={"entity_id": maelis_id}
        ).json()
        old_task_after = next(item for item in after if item["agenda_id"] == old_task["agenda_id"])
        assert old_task_after["status"] == "blocked"
        profile_after = client.get(
            f"/api/sessions/{session_id}/entities/{maelis_id}/behavior"
        ).json()["profile"]
        assert profile_after["needs"]["fatigue"] == 50
        assert any(
            item["action_id"] == "practice_after_change"
            and item["status"] == "scheduled"
            for item in after
        )



def test_autonomous_planner_uses_only_individually_perceived_recorded_events():
    with TestClient(app) as client:
        seeded = client.post("/api/demo/seed", json={}).json()
        world_id, session_id = seeded["world_id"], seeded["session_id"]
        maelis_id = f"{world_id}:maelis-orven"
        brina_id = f"{world_id}:brina-solcor"

        profile = {
            "traits": {"curiosity": 80},
            "needs": {},
            "emotions": [],
            "goals": [],
            "capabilities": ["investigate"],
            "resources": {},
        }
        saved_profile = client.put(
            f"/api/sessions/{session_id}/entities/{maelis_id}/behavior",
            json={"profile": profile},
        )
        assert saved_profile.status_code == 200, saved_profile.text

        catalog = {
            "schema_version": 1,
            "actions": [{
                "action_id": "investigate_known_clue",
                "category": "research",
                "base_priority": 10,
                "tags": ["research", "knowledge"],
                "required_capabilities": ["investigate"],
                "required_conditions": {"knows_event_kind:clue": True},
                "duration_minutes": 30,
                "autonomous_allowed": True,
            }],
            "patterns": [],
        }
        saved_catalog = client.put(
            f"/api/worlds/{world_id}/behavior/catalog", json=catalog
        )
        assert saved_catalog.status_code == 200, saved_catalog.text

        hidden_event_id = uuid.uuid4().hex
        other_witness_event_id = uuid.uuid4().hex
        private_message_id = uuid.uuid4().hex
        with database.transaction() as conn:
            next_index = conn.execute(
                "SELECT COALESCE(MAX(turn_index),0)+1 AS n FROM messages WHERE session_id=?",
                (session_id,),
            ).fetchone()["n"]
            conn.execute(
                "INSERT INTO messages(id,session_id,turn_id,turn_index,role,recipient_entity_id,"
                "content,provider,generation_status,metadata_json) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    private_message_id, session_id, "private-clue-turn", next_index, "assistant",
                    brina_id, "Una conversación privada sobre una pista.", "mock", "complete",
                    json.dumps({"visibility": "private", "audience_ids": [brina_id]}),
                ),
            )
            # Deliberately inconsistent legacy data: the witness list says Maelis,
            # but the private source audience contains only Brina. Fail closed.
            conn.execute(
                "INSERT INTO events(id,session_id,turn_id,external_ref,kind,entity_id,description,"
                "witnesses_json,status,source_message_id) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    hidden_event_id, session_id, "private-clue-turn", "private-clue",
                    "clue", "", "Una pista fue comentada en privado.",
                    json.dumps([maelis_id]), "recorded", private_message_id,
                ),
            )
            conn.execute(
                "INSERT INTO events(id,session_id,turn_id,external_ref,kind,entity_id,description,"
                "witnesses_json,status,source_message_id) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    other_witness_event_id, session_id, "brina-clue-turn", "brina-clue",
                    "clue", "", "Brina encuentra una pista sin Maelis.",
                    json.dumps([brina_id]), "recorded", "",
                ),
            )
            conn.execute(
                "UPDATE sessions SET day=1,minute_of_day=481 WHERE id=?",
                (session_id,),
            )
            first_tick = tick_behavior_runtime(conn, session_id, 480, 481)

        assert first_tick["planned"] == 0
        assert client.get(
            f"/api/sessions/{session_id}/agendas", params={"entity_id": maelis_id}
        ).json() == []

        direct_event_id = uuid.uuid4().hex
        with database.transaction() as conn:
            conn.execute(
                "INSERT INTO events(id,session_id,turn_id,external_ref,kind,entity_id,description,"
                "witnesses_json,status,source_message_id) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    direct_event_id, session_id, "maelis-clue-turn", "maelis-clue",
                    "clue", "", "Maelis observa directamente una pista.",
                    json.dumps([maelis_id]), "recorded", "",
                ),
            )
            conn.execute(
                "UPDATE sessions SET day=1,minute_of_day=482 WHERE id=?",
                (session_id,),
            )
            second_tick = tick_behavior_runtime(conn, session_id, 481, 482)

        assert second_tick["planned"] == 1
        agendas = client.get(
            f"/api/sessions/{session_id}/agendas", params={"entity_id": maelis_id}
        ).json()
        automatic = [
            item for item in agendas
            if item["status"] == "scheduled" and item["context"].get("_autonomous_plan")
        ]
        assert len(automatic) == 1
        context = automatic[0]["context"]
        assert context["conditions"]["knows_event_kind:clue"] is True
        assert direct_event_id in context["perception"]["source_event_ids"]
        assert hidden_event_id not in context["perception"]["source_event_ids"]
        assert other_witness_event_id not in context["perception"]["source_event_ids"]
        assert automatic[0]["context"]["_autonomous_plan"]["planner_version"] == 5



def test_environment_observations_are_personal_source_backed_and_replan_agendas():
    with TestClient(app) as client:
        seeded = client.post("/api/demo/seed", json={}).json()
        world_id, session_id = seeded["world_id"], seeded["session_id"]
        brina_id = f"{world_id}:brina-solcor"
        maelis_id = f"{world_id}:maelis-orven"

        for entity_id in (brina_id, maelis_id):
            saved = client.put(
                f"/api/sessions/{session_id}/entities/{entity_id}/behavior",
                json={"profile": {
                    "traits": {"caution": 70},
                    "needs": {},
                    "emotions": [],
                    "goals": [],
                    "capabilities": ["observe"],
                    "resources": {},
                }},
            )
            assert saved.status_code == 200, saved.text

        catalog = {
            "schema_version": 1,
            "actions": [
                {
                    "action_id": "prepare_for_rain",
                    "category": "safety",
                    "base_priority": 12,
                    "tags": ["weather", "safety"],
                    "required_capabilities": ["observe"],
                    "required_conditions": {"observes_weather:rainy": True},
                    "duration_minutes": 30,
                    "risk_level": 5,
                    "autonomous_allowed": True,
                },
                {
                    "action_id": "respond_to_local_danger",
                    "category": "safety",
                    "base_priority": 12,
                    "tags": ["safety", "watch"],
                    "required_capabilities": ["observe"],
                    "required_conditions": {"observes_local_safety:danger": True},
                    "duration_minutes": 30,
                    "risk_level": 5,
                    "autonomous_allowed": True,
                },
            ],
            "patterns": [],
        }
        saved_catalog = client.put(
            f"/api/worlds/{world_id}/behavior/catalog", json=catalog
        )
        assert saved_catalog.status_code == 200, saved_catalog.text

        source_event_id = uuid.uuid4().hex
        with database.transaction() as conn:
            conn.execute(
                "INSERT INTO events(id,session_id,turn_id,external_ref,kind,entity_id,description,"
                "witnesses_json,status,source_message_id) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    source_event_id, session_id, "weather-observation-turn", "weather-source",
                    "observation", "", "Brina observa que empieza a llover.",
                    json.dumps([brina_id]), "recorded", "",
                ),
            )

        payload = {
            "request_id": "brina-weather-0001",
            "observer_entity_id": brina_id,
            "observation_kind": "weather",
            "value_key": "rainy",
            "source_event_id": source_event_id,
            "details": "Lluvia visible en el claro.",
            "valid_for_minutes": 60,
        }
        recorded = client.post(
            f"/api/sessions/{session_id}/environment/observations", json=payload
        )
        assert recorded.status_code == 200, recorded.text
        result = recorded.json()
        assert result["created"] is True
        assert result["clock_advanced"] is False
        assert result["planned_activities"] == 1
        assert result["observation"]["location"] == "Claro en el Bosque de las Bestias"

        duplicate = client.post(
            f"/api/sessions/{session_id}/environment/observations", json=payload
        )
        assert duplicate.status_code == 200, duplicate.text
        assert duplicate.json()["duplicate"] is True
        assert duplicate.json()["observation"]["id"] == result["observation"]["id"]

        brina_agendas = client.get(
            f"/api/sessions/{session_id}/agendas", params={"entity_id": brina_id}
        ).json()
        brina_auto = [
            item for item in brina_agendas
            if item["status"] == "scheduled" and item["context"].get("_autonomous_plan")
        ]
        assert len(brina_auto) == 1
        assert brina_auto[0]["action_id"] == "prepare_for_rain"
        assert brina_auto[0]["context"]["_autonomous_plan"]["planner_version"] == 5
        assert brina_auto[0]["context"]["conditions"]["observes_weather:rainy"] is True
        assert "observes_local_safety:danger" not in brina_auto[0]["context"]["conditions"]
        environmental = brina_auto[0]["context"]["perception"]["environment_observations"]
        assert len(environmental) == 1
        assert environmental[0]["source_event_id"] == source_event_id

        # Maelis shares the same location but did not witness the source event.
        assert client.get(
            f"/api/sessions/{session_id}/agendas", params={"entity_id": maelis_id}
        ).json() == []

        invalid_source = uuid.uuid4().hex
        with database.transaction() as conn:
            conn.execute(
                "INSERT INTO events(id,session_id,turn_id,external_ref,kind,entity_id,description,"
                "witnesses_json,status,source_message_id) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    invalid_source, session_id, "hidden-weather-turn", "hidden-weather",
                    "observation", "", "Maelis no presencia la lluvia.",
                    json.dumps([maelis_id]), "recorded", "",
                ),
            )
        unauthorized = dict(payload)
        unauthorized["request_id"] = "brina-weather-0002"
        unauthorized["source_event_id"] = invalid_source
        denied = client.post(
            f"/api/sessions/{session_id}/environment/observations", json=unauthorized
        )
        assert denied.status_code == 422


def test_expired_environment_observation_blocks_not_yet_started_autonomous_action():
    with TestClient(app) as client:
        seeded = client.post("/api/demo/seed", json={}).json()
        world_id, session_id = seeded["world_id"], seeded["session_id"]
        brina_id = f"{world_id}:brina-solcor"
        profile = {
            "traits": {"caution": 70},
            "needs": {"fatigue": 50},
            "emotions": [],
            "goals": [],
            "capabilities": ["observe"],
            "resources": {},
        }
        saved = client.put(
            f"/api/sessions/{session_id}/entities/{brina_id}/behavior",
            json={"profile": profile},
        )
        assert saved.status_code == 200, saved.text
        catalog = {
            "schema_version": 1,
            "actions": [{
                "action_id": "prepare_for_rain",
                "category": "safety",
                "base_priority": 12,
                "tags": ["weather", "safety"],
                "required_capabilities": ["observe"],
                "required_conditions": {"observes_weather:rainy": True},
                "duration_minutes": 30,
                "risk_level": 5,
                "autonomous_allowed": True,
                "effects": {"need_deltas": {"fatigue": -20}},
            }],
            "patterns": [],
        }
        assert client.put(
            f"/api/worlds/{world_id}/behavior/catalog", json=catalog
        ).status_code == 200

        source_event_id = uuid.uuid4().hex
        with database.transaction() as conn:
            conn.execute(
                "INSERT INTO events(id,session_id,turn_id,external_ref,kind,entity_id,description,"
                "witnesses_json,status,source_message_id) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    source_event_id, session_id, "expiring-weather-turn", "expiring-weather",
                    "observation", "", "Brina ve lluvia durante un instante.",
                    json.dumps([brina_id]), "recorded", "",
                ),
            )

        recorded = client.post(
            f"/api/sessions/{session_id}/environment/observations",
            json={
                "request_id": "brina-weather-expire",
                "observer_entity_id": brina_id,
                "observation_kind": "weather",
                "value_key": "rainy",
                "source_event_id": source_event_id,
                "valid_for_minutes": 1,
            },
        )
        assert recorded.status_code == 200, recorded.text
        before = client.get(
            f"/api/sessions/{session_id}/agendas", params={"entity_id": brina_id}
        ).json()
        automatic = next(
            item for item in before
            if item["status"] == "scheduled" and item["context"].get("_autonomous_plan")
        )

        with database.transaction() as conn:
            conn.execute(
                "UPDATE sessions SET day=1,minute_of_day=481 WHERE id=?",
                (session_id,),
            )
            tick = tick_behavior_runtime(conn, session_id, 480, 481)

        assert tick["blocked"] == 1
        assert tick["planned"] == 0
        after = client.get(
            f"/api/sessions/{session_id}/agendas", params={"entity_id": brina_id}
        ).json()
        blocked = next(item for item in after if item["agenda_id"] == automatic["agenda_id"])
        assert blocked["status"] == "blocked"
        profile_after = client.get(
            f"/api/sessions/{session_id}/entities/{brina_id}/behavior"
        ).json()["profile"]
        assert profile_after["needs"]["fatigue"] == 50


def test_environment_observations_are_restored_with_turn_snapshots():
    with TestClient(app) as client:
        seeded = client.post("/api/demo/seed", json={}).json()
        session_id = seeded["session_id"]
        brina_id = f'{seeded["world_id"]}:brina-solcor'
        source_event_id = uuid.uuid4().hex
        with database.transaction() as conn:
            conn.execute(
                "INSERT INTO events(id,session_id,turn_id,external_ref,kind,entity_id,description,"
                "witnesses_json,status,source_message_id) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    source_event_id, session_id, "snapshot-weather-turn", "snapshot-weather",
                    "observation", "", "Brina observa nubes.",
                    json.dumps([brina_id]), "recorded", "",
                ),
            )
            conn.execute(
                "INSERT INTO session_environment_observations("
                "id,session_id,request_id,observer_entity_id,location,observation_kind,value_key,"
                "details,observed_total_minutes,valid_until_total_minutes,source_event_id"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    uuid.uuid4().hex, session_id, "snapshot-weather-0001", brina_id,
                    "Claro en el Bosque de las Bestias", "weather", "cloudy",
                    "Nubes visibles.", 480, 540, source_event_id,
                ),
            )
            snapshot = main_module.capture_turn_state(conn, session_id)
            conn.execute(
                "DELETE FROM session_environment_observations WHERE session_id=?",
                (session_id,),
            )
            main_module.restore_turn_state(conn, session_id, snapshot)
            restored = conn.execute(
                "SELECT observer_entity_id,value_key,valid_until_total_minutes "
                "FROM session_environment_observations WHERE session_id=?",
                (session_id,),
            ).fetchall()

        assert len(restored) == 1
        assert restored[0]["observer_entity_id"] == brina_id
        assert restored[0]["value_key"] == "cloudy"
        assert restored[0]["valid_until_total_minutes"] == 540



def test_backup_restore_preserves_environment_observations_and_source_events():
    with TestClient(app) as client:
        seeded = client.post("/api/demo/seed", json={}).json()
        session_id = seeded["session_id"]
        brina_id = f'{seeded["world_id"]}:brina-solcor'
        source_event_id = uuid.uuid4().hex
        with database.transaction() as conn:
            conn.execute(
                "INSERT INTO events(id,session_id,turn_id,external_ref,kind,entity_id,description,"
                "witnesses_json,status,source_message_id) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    source_event_id, session_id, "backup-weather-turn", "backup-weather-source",
                    "observation", "", "Brina observa cielo despejado.",
                    json.dumps([brina_id]), "recorded", "",
                ),
            )

        recorded = client.post(
            f"/api/sessions/{session_id}/environment/observations",
            json={
                "request_id": "backup-weather-0001",
                "observer_entity_id": brina_id,
                "observation_kind": "weather",
                "value_key": "sunny",
                "source_event_id": source_event_id,
                "valid_for_minutes": 90,
            },
        )
        assert recorded.status_code == 200, recorded.text

        backup = client.post(f"/api/sessions/{session_id}/backup", json={})
        assert backup.status_code == 200, backup.text
        backup_name = backup.json()["backup_name"]

        with database.transaction() as conn:
            conn.execute(
                "DELETE FROM session_environment_observations WHERE session_id=?",
                (session_id,),
            )
        restored = client.post(
            f"/api/sessions/{session_id}/restore",
            json={"backup_name": backup_name, "confirmation": "RESTAURAR"},
        )
        assert restored.status_code == 200, restored.text
        with database.connection() as conn:
            observation = conn.execute(
                "SELECT observer_entity_id,value_key,source_event_id "
                "FROM session_environment_observations WHERE session_id=?",
                (session_id,),
            ).fetchone()
            source = conn.execute(
                "SELECT status,kind FROM events WHERE id=? AND session_id=?",
                (source_event_id, session_id),
            ).fetchone()
        assert observation is not None
        assert observation["observer_entity_id"] == brina_id
        assert observation["value_key"] == "sunny"
        assert observation["source_event_id"] == source_event_id
        assert source["status"] == "recorded"
        assert source["kind"] == "observation"



def test_environment_aware_planner_keeps_legacy_v2_and_v3_signature_formats():
    import hashlib
    from canon_manager.behavior_runtime import (
        _autonomous_profile_signature,
        _autonomous_state_signature,
    )

    profile = {
        "traits": {"caution": 70},
        "needs": {},
        "emotions": [],
        "goals": [],
        "capabilities": ["observe"],
        "resources": {},
    }
    catalog_signature = "catalog-signature"
    location = "Claro"
    conditions = {"knows_event_kind:observation": True}

    profile_signature = _autonomous_profile_signature(profile)
    location_signature = hashlib.sha256(location.encode("utf-8")).hexdigest()
    expected_v2 = hashlib.sha256(
        f"{profile_signature}|{catalog_signature}|{location_signature}".encode("utf-8")
    ).hexdigest()
    condition_payload = json.dumps(
        dict(sorted(conditions.items())),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    condition_signature = hashlib.sha256(condition_payload.encode("utf-8")).hexdigest()
    expected_v3 = hashlib.sha256(
        f"{profile_signature}|{catalog_signature}|{location_signature}|{condition_signature}".encode("utf-8")
    ).hexdigest()

    assert _autonomous_state_signature(
        profile, catalog_signature, location
    ) == expected_v2
    assert _autonomous_state_signature(
        profile, catalog_signature, location, conditions
    ) == expected_v3
    assert _autonomous_state_signature(
        profile, catalog_signature, location, conditions, {"environment_observations": []}
    ) != expected_v3



def test_narrator_environment_proposals_wait_for_event_approval_then_replan_only_for_observers():
    with TestClient(app) as client:
        seeded = client.post("/api/demo/seed", json={}).json()
        world_id, session_id = seeded["world_id"], seeded["session_id"]
        brina_id = f"{world_id}:brina-solcor"
        maelis_id = f"{world_id}:maelis-orven"

        profile = {
            "traits": {"caution": 70},
            "needs": {},
            "emotions": [],
            "goals": [],
            "capabilities": ["observe"],
            "resources": {},
        }
        saved_profile = client.put(
            f"/api/sessions/{session_id}/entities/{brina_id}/behavior",
            json={"profile": profile},
        )
        assert saved_profile.status_code == 200, saved_profile.text
        catalog = {
            "schema_version": 1,
            "actions": [{
                "action_id": "prepare_for_rain",
                "category": "safety",
                "base_priority": 12,
                "tags": ["weather", "safety"],
                "required_capabilities": ["observe"],
                "required_conditions": {"observes_weather:rainy": True},
                "duration_minutes": 30,
                "risk_level": 5,
                "autonomous_allowed": True,
            }],
            "patterns": [],
        }
        assert client.put(
            f"/api/worlds/{world_id}/behavior/catalog", json=catalog
        ).status_code == 200

        result = NarratorResponse(
            narration="Brina observa que empieza a llover.",
            events=[EventProposal(
                ref="weather-event-01",
                kind="observation",
                description="Brina observa lluvia en la ubicación actual.",
                witness_ids=[brina_id],
            )],
            environment_observations=[EnvironmentObservationProposal(
                event_ref="weather-event-01",
                observer_entity_id=brina_id,
                observation_kind="weather",
                value_key="rainy",
                details="Lluvia visible.",
                valid_for_minutes=45,
            )],
        )
        turn_id, _, pending_notes = _apply_synthetic_result(
            session_id, "Observo con Brina que empieza a llover.", result
        )

        with database.connection() as conn:
            event = conn.execute(
                "SELECT id,status FROM events WHERE session_id=? AND turn_id=?",
                (session_id, turn_id),
            ).fetchone()
            proposal = conn.execute(
                "SELECT id,status,field FROM state_changes WHERE session_id=? AND turn_id=?",
                (session_id, turn_id),
            ).fetchone()
            observations_before = conn.execute(
                "SELECT COUNT(*) FROM session_environment_observations WHERE session_id=?",
                (session_id,),
            ).fetchone()[0]
        assert event["status"] == "pending"
        assert proposal["status"] == "pending"
        assert proposal["field"] == "environment_observation"
        assert observations_before == 0
        assert any("requiere aprobación" in note for note in pending_notes)

        state_before = client.get(f"/api/sessions/{session_id}/state").json()
        pending_event = next(item for item in state_before["pending_events"] if item["id"] == event["id"])
        assert len(pending_event["environment_observation_proposals"]) == 1
        assert pending_event["environment_observation_proposals"][0]["value_key"] == "rainy"
        assert all(item["field"] != "environment_observation" for item in state_before["pending_changes"])

        approved = client.post(f"/api/sessions/{session_id}/events/{event['id']}/approve")
        assert approved.status_code == 200, approved.text
        approved_data = approved.json()
        assert len(approved_data["environment_observations"]) == 1
        assert approved_data["planned_activities"] == 1
        assert approved_data["clock_advanced"] is False

        with database.connection() as conn:
            rows = conn.execute(
                "SELECT observer_entity_id,location,observation_kind,value_key,source_event_id,"
                "observed_total_minutes,valid_until_total_minutes "
                "FROM session_environment_observations WHERE session_id=?",
                (session_id,),
            ).fetchall()
            proposal_after = conn.execute(
                "SELECT status FROM state_changes WHERE id=?", (proposal["id"],)
            ).fetchone()
        assert len(rows) == 1
        assert rows[0]["observer_entity_id"] == brina_id
        assert rows[0]["location"] == state_before["state"]["location"]
        assert rows[0]["observation_kind"] == "weather"
        assert rows[0]["value_key"] == "rainy"
        assert rows[0]["source_event_id"] == event["id"]
        assert rows[0]["observed_total_minutes"] == 480
        assert rows[0]["valid_until_total_minutes"] == 525
        assert proposal_after["status"] == "accepted"
        assert client.get(f"/api/sessions/{session_id}/state").json()["state"]["minute_of_day"] == state_before["state"]["minute_of_day"]

        brina_agendas = client.get(
            f"/api/sessions/{session_id}/agendas", params={"entity_id": brina_id}
        ).json()
        automatic = [
            item for item in brina_agendas
            if item["status"] == "scheduled" and item["context"].get("_autonomous_plan")
        ]
        assert len(automatic) == 1
        assert automatic[0]["action_id"] == "prepare_for_rain"
        assert automatic[0]["context"]["conditions"]["observes_weather:rainy"] is True

        with database.connection() as conn:
            maelis_count = conn.execute(
                "SELECT COUNT(*) FROM session_environment_observations "
                "WHERE session_id=? AND observer_entity_id=?",
                (session_id, maelis_id),
            ).fetchone()[0]
        assert maelis_count == 0

        duplicate_approval = client.post(f"/api/sessions/{session_id}/events/{event['id']}/approve")
        assert duplicate_approval.status_code == 404


def test_rejecting_narrator_environment_event_discards_its_observation_proposal():
    with TestClient(app) as client:
        seeded = client.post("/api/demo/seed", json={}).json()
        world_id, session_id = seeded["world_id"], seeded["session_id"]
        brina_id = f"{world_id}:brina-solcor"
        result = NarratorResponse(
            narration="Brina observa que el sendero está bloqueado.",
            events=[EventProposal(
                ref="safety-event-01",
                kind="observation",
                description="Brina observa un bloqueo en el sendero.",
                witness_ids=[brina_id],
            )],
            environment_observations=[EnvironmentObservationProposal(
                event_ref="safety-event-01",
                observer_entity_id=brina_id,
                observation_kind="local_safety",
                value_key="danger",
                details="El paso está bloqueado.",
            )],
        )
        turn_id, _, _ = _apply_synthetic_result(
            session_id, "Brina observa el sendero bloqueado.", result
        )
        with database.connection() as conn:
            event = conn.execute(
                "SELECT id,status FROM events WHERE session_id=? AND turn_id=?",
                (session_id, turn_id),
            ).fetchone()
        assert event["status"] == "pending"

        rejected = client.post(f"/api/sessions/{session_id}/events/{event['id']}/reject")
        assert rejected.status_code == 200
        with database.connection() as conn:
            status = conn.execute(
                "SELECT status FROM state_changes WHERE session_id=? AND turn_id=? "
                "AND field='environment_observation'",
                (session_id, turn_id),
            ).fetchone()
            count = conn.execute(
                "SELECT COUNT(*) FROM session_environment_observations "
                "WHERE session_id=? AND source_event_id=?",
                (session_id, event["id"]),
            ).fetchone()[0]
        assert status["status"] == "rejected"
        assert count == 0


def test_environment_proposal_for_non_witness_is_discarded_without_pending_effect():
    with TestClient(app) as client:
        seeded = client.post("/api/demo/seed", json={}).json()
        world_id, session_id = seeded["world_id"], seeded["session_id"]
        brina_id = f"{world_id}:brina-solcor"
        maelis_id = f"{world_id}:maelis-orven"
        result = NarratorResponse(
            narration="Brina observa el sendero.",
            events=[EventProposal(
                ref="invalid-observer-event",
                kind="observation",
                description="Brina inspecciona el sendero.",
                witness_ids=[brina_id],
            )],
            environment_observations=[EnvironmentObservationProposal(
                event_ref="invalid-observer-event",
                observer_entity_id=maelis_id,
                observation_kind="local_safety",
                value_key="danger",
            )],
        )
        turn_id, _, pending_notes = _apply_synthetic_result(
            session_id, "Observo el sendero.", result
        )
        with database.connection() as conn:
            event = conn.execute(
                "SELECT status FROM events WHERE session_id=? AND turn_id=?",
                (session_id, turn_id),
            ).fetchone()
            proposals = conn.execute(
                "SELECT COUNT(*) FROM state_changes WHERE session_id=? AND turn_id=? "
                "AND field='environment_observation'",
                (session_id, turn_id),
            ).fetchone()[0]
            observations = conn.execute(
                "SELECT COUNT(*) FROM session_environment_observations WHERE session_id=?",
                (session_id,),
            ).fetchone()[0]
        assert event["status"] == "recorded"
        assert proposals == 0
        assert observations == 0
        assert any("no figura como testigo explícito" in note for note in pending_notes)



def test_delayed_event_approval_does_not_refresh_an_expired_environment_observation():
    with TestClient(app) as client:
        seeded = client.post("/api/demo/seed", json={}).json()
        world_id, session_id = seeded["world_id"], seeded["session_id"]
        brina_id = f"{world_id}:brina-solcor"

        profile = {
            "traits": {"caution": 70},
            "needs": {},
            "emotions": [],
            "goals": [],
            "capabilities": ["observe"],
            "resources": {},
        }
        assert client.put(
            f"/api/sessions/{session_id}/entities/{brina_id}/behavior",
            json={"profile": profile},
        ).status_code == 200
        catalog = {
            "schema_version": 1,
            "actions": [{
                "action_id": "prepare_for_rain",
                "category": "safety",
                "base_priority": 12,
                "tags": ["weather", "safety"],
                "required_capabilities": ["observe"],
                "required_conditions": {"observes_weather:rainy": True},
                "duration_minutes": 30,
                "risk_level": 5,
                "autonomous_allowed": True,
            }],
            "patterns": [],
        }
        assert client.put(
            f"/api/worlds/{world_id}/behavior/catalog", json=catalog
        ).status_code == 200

        result = NarratorResponse(
            narration="Brina observa lluvia en el claro.",
            events=[EventProposal(
                ref="delayed-weather-event",
                kind="observation",
                description="Brina observa lluvia en el claro.",
                witness_ids=[brina_id],
            )],
            environment_observations=[EnvironmentObservationProposal(
                event_ref="delayed-weather-event",
                observer_entity_id=brina_id,
                observation_kind="weather",
                value_key="rainy",
                valid_for_minutes=45,
            )],
        )
        turn_id, _, _ = _apply_synthetic_result(
            session_id, "Observo la lluvia con Brina.", result
        )
        with database.transaction() as conn:
            event = conn.execute(
                "SELECT id,status FROM events WHERE session_id=? AND turn_id=?",
                (session_id, turn_id),
            ).fetchone()
            conn.execute(
                "UPDATE sessions SET minute_of_day=600 WHERE id=?",
                (session_id,),
            )
        assert event["status"] == "pending"

        approved = client.post(
            f"/api/sessions/{session_id}/events/{event['id']}/approve"
        )
        assert approved.status_code == 200, approved.text
        assert approved.json()["environment_observations"][0]["observed_total_minutes"] == 480
        assert approved.json()["environment_observations"][0]["valid_until_total_minutes"] == 525
        assert approved.json()["planned_activities"] == 0

        with database.connection() as conn:
            observation = conn.execute(
                "SELECT location,observed_total_minutes,valid_until_total_minutes "
                "FROM session_environment_observations WHERE session_id=?",
                (session_id,),
            ).fetchone()
        assert observation["observed_total_minutes"] == 480
        assert observation["valid_until_total_minutes"] == 525
        agendas = client.get(
            f"/api/sessions/{session_id}/agendas", params={"entity_id": brina_id}
        ).json()
        assert not [
            item for item in agendas
            if item["status"] == "scheduled" and item["context"].get("_autonomous_plan")
        ]



def _entity_ids_by_name(client, world_id):
    return {
        item["name"]: item["id"]
        for item in client.get(f"/api/worlds/{world_id}/entities").json()
    }


def _record_source_event(session_id, protagonist_id, event_ref="original-clue"):
    result = NarratorResponse(
        narration="El protagonista presencia una pista concreta.",
        events=[EventProposal(
            ref=event_ref,
            kind="clue",
            entity_id=protagonist_id,
            description="El protagonista encuentra una marca reciente en el tronco.",
            witness_ids=[protagonist_id],
            continuity=True,
            importance=4,
        )],
    )
    _apply_synthetic_result(session_id, "Observo la marca del tronco.", result)
    with database.connection() as conn:
        row = conn.execute(
            "SELECT id,status FROM events WHERE session_id=? AND external_ref=? "
            "ORDER BY rowid DESC LIMIT 1",
            (session_id, event_ref),
        ).fetchone()
    assert row is not None and row["status"] == "recorded"
    return str(row["id"])


def test_testimony_waits_for_approval_and_grants_only_an_attributed_report_to_recipient():
    with TestClient(app) as client:
        seeded = client.post("/api/demo/seed", json={}).json()
        world_id, session_id = seeded["world_id"], seeded["session_id"]
        ids = _entity_ids_by_name(client, world_id)
        protagonist_id = next(
            value for name, value in ids.items()
            if name.lower() in {"protagonista", "protagonist"}
        )
        brina_id = ids["Brina Solcor"]
        maelis_id = ids["Maelis Orven"]
        source_event_id = _record_source_event(session_id, protagonist_id)

        conversation = NarratorResponse(
            narration="El protagonista le cuenta a Brina lo que presenció.",
            events=[EventProposal(
                ref="tell-brina-about-clue",
                kind="knowledge",
                entity_id=protagonist_id,
                description="El protagonista comunica a Brina su observación de la marca.",
                witness_ids=[protagonist_id, brina_id],
            )],
            knowledge_transmissions=[KnowledgeTransmissionProposal(
                event_ref="tell-brina-about-clue",
                source_event_id=source_event_id,
                sender_entity_id=protagonist_id,
                recipient_entity_id=brina_id,
                transmission_kind="testimony",
                version_text="Vi una marca reciente en el tronco; parece hecha hace poco.",
            )],
        )
        turn_id, _, pending_notes = _apply_synthetic_result(
            session_id, "Le cuento a Brina lo que vi en el tronco.", conversation
        )

        with database.connection() as conn:
            communication = conn.execute(
                "SELECT id,status FROM events WHERE session_id=? AND turn_id=?",
                (session_id, turn_id),
            ).fetchone()
            pending = conn.execute(
                "SELECT id,status,field FROM state_changes WHERE session_id=? AND turn_id=? "
                "AND field='knowledge_transmission'",
                (session_id, turn_id),
            ).fetchone()
            before_count = conn.execute(
                "SELECT COUNT(*) FROM session_knowledge_transmissions WHERE session_id=?",
                (session_id,),
            ).fetchone()[0]
        assert communication["status"] == "pending"
        assert pending["status"] == "pending"
        assert before_count == 0
        assert any("aprobación" in note for note in pending_notes)

        state_before = client.get(f"/api/sessions/{session_id}/state").json()
        pending_event = next(
            item for item in state_before["pending_events"]
            if item["id"] == communication["id"]
        )
        assert len(pending_event["knowledge_transmission_proposals"]) == 1
        assert pending_event["knowledge_transmission_proposals"][0]["version_text"].startswith("Vi una marca")

        approved = client.post(
            f"/api/sessions/{session_id}/events/{communication['id']}/approve"
        )
        assert approved.status_code == 200, approved.text
        approved_data = approved.json()
        assert len(approved_data["knowledge_transmissions"]) == 1
        transmission_id = approved_data["knowledge_transmissions"][0]["transmission_id"]
        assert approved_data["clock_advanced"] is False

        with database.connection() as conn:
            brina_conditions, brina_metadata = _entity_perception_context(conn, session_id, brina_id)
            maelis_conditions, maelis_metadata = _entity_perception_context(conn, session_id, maelis_id)
            row = conn.execute(
                "SELECT source_event_id,communication_event_id,sender_entity_id,recipient_entity_id,"
                "transmission_kind,version_text,location FROM session_knowledge_transmissions WHERE id=?",
                (transmission_id,),
            ).fetchone()
            assert row["source_event_id"] == source_event_id
            assert row["communication_event_id"] == communication["id"]
            assert row["sender_entity_id"] == protagonist_id
            assert row["recipient_entity_id"] == brina_id
            assert row["transmission_kind"] == "testimony"
            assert "heard_testimony_of_event:" + source_event_id in brina_conditions
            assert source_event_id not in brina_metadata["source_event_ids"]
            assert source_event_id not in maelis_metadata["source_event_ids"]
            assert not maelis_metadata["knowledge_reports"]
            assert not any(key.endswith(source_event_id) for key in maelis_conditions if key.startswith("heard_"))

            state_snapshot = main_module.capture_turn_state(conn, session_id)
            conn.execute(
                "DELETE FROM session_knowledge_transmissions WHERE session_id=?",
                (session_id,),
            )
            main_module.restore_turn_state(conn, session_id, state_snapshot)
            restored_count = conn.execute(
                "SELECT COUNT(*) FROM session_knowledge_transmissions WHERE session_id=?",
                (session_id,),
            ).fetchone()[0]
        assert restored_count == 1

        # The normal session context labels the statement as an unverified report.
        with database.connection() as conn:
            session = session_row(conn, session_id)
            context = build_context(
                conn, session, "Brina, ¿qué sabes de la marca?", brina_id,
                "current-test-turn", visibility="scene",
            )
        brina_context = next(item for item in context["participants"] if item["id"] == brina_id)
        assert brina_context["knowledge_reports"][0]["epistemic_status"] == "reported_not_verified"
        assert brina_context["knowledge_reports"][0]["sender_entity_id"] == protagonist_id
        assert brina_context["knowledge_reports"][0]["reported_version"].startswith("Vi una marca")


def test_received_testimony_can_be_retransmitted_only_as_a_linked_rumor():
    with TestClient(app) as client:
        seeded = client.post("/api/demo/seed", json={}).json()
        world_id, session_id = seeded["world_id"], seeded["session_id"]
        ids = _entity_ids_by_name(client, world_id)
        protagonist_id = next(
            value for name, value in ids.items()
            if name.lower() in {"protagonista", "protagonist"}
        )
        brina_id = ids["Brina Solcor"]
        maelis_id = ids["Maelis Orven"]
        source_event_id = _record_source_event(session_id, protagonist_id, "relay-source-clue")

        first = NarratorResponse(
            narration="El protagonista comunica a Brina su observación.",
            events=[EventProposal(
                ref="first-testimony",
                kind="knowledge",
                entity_id=protagonist_id,
                description="El protagonista cuenta a Brina lo que vio.",
                witness_ids=[protagonist_id, brina_id],
            )],
            knowledge_transmissions=[KnowledgeTransmissionProposal(
                event_ref="first-testimony",
                source_event_id=source_event_id,
                sender_entity_id=protagonist_id,
                recipient_entity_id=brina_id,
                transmission_kind="testimony",
                version_text="Vi una marca reciente en el tronco.",
            )],
        )
        first_turn, _, _ = _apply_synthetic_result(
            session_id, "Le cuento a Brina lo que vi.", first
        )
        with database.connection() as conn:
            first_event = conn.execute(
                "SELECT id FROM events WHERE session_id=? AND turn_id=?",
                (session_id, first_turn),
            ).fetchone()
        first_approved = client.post(
            f"/api/sessions/{session_id}/events/{first_event['id']}/approve"
        )
        assert first_approved.status_code == 200, first_approved.text
        parent_id = first_approved.json()["knowledge_transmissions"][0]["transmission_id"]

        relay = NarratorResponse(
            narration="Brina le repite a Maelis la información que recibió.",
            events=[EventProposal(
                ref="brina-relays-rumor",
                kind="rumor",
                entity_id=brina_id,
                description="Brina transmite a Maelis la versión que le contó el protagonista.",
                witness_ids=[brina_id, maelis_id],
            )],
            knowledge_transmissions=[KnowledgeTransmissionProposal(
                event_ref="brina-relays-rumor",
                source_event_id=source_event_id,
                sender_entity_id=brina_id,
                recipient_entity_id=maelis_id,
                transmission_kind="rumor",
                version_text="El protagonista dice que vio una marca reciente en el tronco.",
                parent_transmission_id=parent_id,
            )],
        )
        second_turn, _, _ = _apply_synthetic_result(
            session_id, "Brina le cuenta a Maelis lo que oyó.", relay
        )
        with database.connection() as conn:
            second_event = conn.execute(
                "SELECT id,status FROM events WHERE session_id=? AND turn_id=?",
                (session_id, second_turn),
            ).fetchone()
        assert second_event["status"] == "pending"

        second_approved = client.post(
            f"/api/sessions/{session_id}/events/{second_event['id']}/approve"
        )
        assert second_approved.status_code == 200, second_approved.text
        transmission = second_approved.json()["knowledge_transmissions"][0]
        assert transmission["transmission_kind"] == "rumor"
        assert transmission["parent_transmission_id"] == parent_id
        with database.connection() as conn:
            maelis_conditions, maelis_metadata = _entity_perception_context(conn, session_id, maelis_id)
            brina_conditions, brina_metadata = _entity_perception_context(conn, session_id, brina_id)
        assert "heard_rumor_of_event:" + source_event_id in maelis_conditions
        assert source_event_id not in maelis_metadata["source_event_ids"]
        assert source_event_id not in brina_metadata["source_event_ids"]
        report = maelis_metadata["knowledge_reports"][0]
        assert report["sender_entity_id"] == brina_id
        assert report["parent_transmission_id"] == parent_id
        assert report["epistemic_status"] == "reported_not_verified"
        assert not any(key.startswith("knows_event_id:") and key.endswith(source_event_id) for key in maelis_conditions)


def test_non_witness_without_prior_report_cannot_transmit_an_event_as_testimony():
    with TestClient(app) as client:
        seeded = client.post("/api/demo/seed", json={}).json()
        world_id, session_id = seeded["world_id"], seeded["session_id"]
        ids = _entity_ids_by_name(client, world_id)
        protagonist_id = next(
            value for name, value in ids.items()
            if name.lower() in {"protagonista", "protagonist"}
        )
        brina_id = ids["Brina Solcor"]
        maelis_id = ids["Maelis Orven"]
        source_event_id = _record_source_event(session_id, protagonist_id, "secret-source-event")

        invalid = NarratorResponse(
            narration="Maelis afirma conocer lo ocurrido, pero no lo presenció ni recibió el relato.",
            events=[EventProposal(
                ref="invalid-maelis-testimony",
                kind="knowledge",
                entity_id=maelis_id,
                description="Maelis afirma a Brina que vio el suceso.",
                witness_ids=[maelis_id, brina_id],
            )],
            knowledge_transmissions=[KnowledgeTransmissionProposal(
                event_ref="invalid-maelis-testimony",
                source_event_id=source_event_id,
                sender_entity_id=maelis_id,
                recipient_entity_id=brina_id,
                transmission_kind="testimony",
                version_text="Yo vi personalmente lo que ocurrió.",
            )],
        )
        turn_id, _, pending_notes = _apply_synthetic_result(
            session_id, "Maelis dice a Brina que vio el suceso.", invalid
        )
        with database.connection() as conn:
            communication = conn.execute(
                "SELECT id,status FROM events WHERE session_id=? AND turn_id=?",
                (session_id, turn_id),
            ).fetchone()
            proposal_count = conn.execute(
                "SELECT COUNT(*) FROM state_changes WHERE session_id=? AND turn_id=? "
                "AND field='knowledge_transmission'",
                (session_id, turn_id),
            ).fetchone()[0]
            transmission_count = conn.execute(
                "SELECT COUNT(*) FROM session_knowledge_transmissions WHERE session_id=?",
                (session_id,),
            ).fetchone()[0]
        assert communication["status"] == "recorded"
        assert proposal_count == 0
        assert transmission_count == 0
        assert any("no presenció ni conoce directamente" in note for note in pending_notes)



def test_planner_v4_keeps_legacy_signature_until_a_new_report_arrives():
    legacy = {
        "source_event_ids": ["event-a"],
        "event_kinds": ["clue"],
        "environment_observations": [],
    }
    with_report = {
        **legacy,
        "knowledge_reports": [{
            "transmission_id": "transmission-1",
            "epistemic_status": "reported_not_verified",
        }],
    }

    # Empty new fields do not invalidate agendas generated by PR #51.
    assert _planner_perception_metadata(legacy, 4) == legacy
    assert _planner_perception_metadata(
        {**legacy, "knowledge_reports": []}, 4
    ) == legacy

    # A newly received report invalidates a legacy v4 future plan once.
    assert _planner_perception_metadata(with_report, 4) == with_report

    # New v5 plans always bind the full attributed-report metadata.
    assert _planner_perception_metadata(legacy, 5) == legacy
    assert _planner_perception_metadata(with_report, 5) == with_report



def test_rejecting_communication_event_never_persists_the_proposed_transmission():
    with TestClient(app) as client:
        seeded = client.post("/api/demo/seed", json={}).json()
        world_id, session_id = seeded["world_id"], seeded["session_id"]
        ids = _entity_ids_by_name(client, world_id)
        protagonist_id = next(
            value for name, value in ids.items()
            if name.lower() in {"protagonista", "protagonist"}
        )
        brina_id = ids["Brina Solcor"]
        source_event_id = _record_source_event(session_id, protagonist_id, "rejected-transmission-source")

        proposal = NarratorResponse(
            narration="El protagonista le cuenta algo a Brina, pero la conversación se rechaza.",
            events=[EventProposal(
                ref="rejected-testimony",
                kind="knowledge",
                entity_id=protagonist_id,
                description="El protagonista intenta contar a Brina lo que observó.",
                witness_ids=[protagonist_id, brina_id],
            )],
            knowledge_transmissions=[KnowledgeTransmissionProposal(
                event_ref="rejected-testimony",
                source_event_id=source_event_id,
                sender_entity_id=protagonist_id,
                recipient_entity_id=brina_id,
                transmission_kind="testimony",
                version_text="Vi una señal junto al sendero.",
            )],
        )
        turn_id, _, _ = _apply_synthetic_result(
            session_id, "Le cuento a Brina lo que observé.", proposal
        )
        with database.connection() as conn:
            communication = conn.execute(
                "SELECT id,status FROM events WHERE session_id=? AND turn_id=?",
                (session_id, turn_id),
            ).fetchone()
            ledger = conn.execute(
                "SELECT id,status FROM state_changes WHERE session_id=? AND turn_id=? "
                "AND field='knowledge_transmission'",
                (session_id, turn_id),
            ).fetchone()
        assert communication["status"] == "pending"
        assert ledger["status"] == "pending"

        rejected = client.post(
            f"/api/sessions/{session_id}/events/{communication['id']}/reject"
        )
        assert rejected.status_code == 200, rejected.text
        with database.connection() as conn:
            event_status = conn.execute(
                "SELECT status FROM events WHERE id=?", (communication["id"],)
            ).fetchone()["status"]
            ledger_status = conn.execute(
                "SELECT status FROM state_changes WHERE id=?", (ledger["id"],)
            ).fetchone()["status"]
            count = conn.execute(
                "SELECT COUNT(*) FROM session_knowledge_transmissions WHERE session_id=?",
                (session_id,),
            ).fetchone()[0]
        assert event_status == "rejected"
        assert ledger_status == "rejected"
        assert count == 0

        with database.connection() as conn:
            _, brina_metadata = _entity_perception_context(conn, session_id, brina_id)
        assert brina_metadata["knowledge_reports"] == []


def test_session_backup_restores_attributed_knowledge_transmissions():
    with TestClient(app) as client:
        seeded = client.post("/api/demo/seed", json={}).json()
        world_id, session_id = seeded["world_id"], seeded["session_id"]
        ids = _entity_ids_by_name(client, world_id)
        protagonist_id = next(
            value for name, value in ids.items()
            if name.lower() in {"protagonista", "protagonist"}
        )
        brina_id = ids["Brina Solcor"]
        source_event_id = uuid.uuid4().hex
        communication_event_id = uuid.uuid4().hex
        correction_event_id = uuid.uuid4().hex
        transmission_id = uuid.uuid4().hex
        correction_id = uuid.uuid4().hex
        with database.transaction() as conn:
            conn.execute(
                "INSERT INTO events(id,session_id,turn_id,external_ref,kind,entity_id,description,"
                "witnesses_json,continuity,importance,status) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    source_event_id, session_id, "backup-knowledge-source", "backup-source",
                    "clue", protagonist_id, "El protagonista vio una señal en una roca.",
                    json.dumps([protagonist_id, brina_id]), 1, 4, "recorded",
                )
            )
            conn.execute(
                "INSERT INTO events(id,session_id,turn_id,external_ref,kind,entity_id,description,"
                "witnesses_json,continuity,importance,status) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    communication_event_id, session_id, "backup-knowledge-conversation",
                    "backup-communication", "knowledge", protagonist_id,
                    "El protagonista contó a Brina lo que vio.",
                    json.dumps([protagonist_id, brina_id]), 0, 1, "recorded",
                )
            )
            conn.execute(
                "INSERT INTO session_knowledge_transmissions("
                "id,session_id,request_id,source_event_id,communication_event_id,"
                "sender_entity_id,recipient_entity_id,transmission_kind,version_text,"
                "location,transmitted_total_minutes,parent_transmission_id"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    transmission_id, session_id, "backup-knowledge-request",
                    source_event_id, communication_event_id, protagonist_id, brina_id,
                    "testimony", "Vi una señal reciente en la roca.",
                    "Claro del bosque", 480, "",
                )
            )
            conn.execute(
                "INSERT INTO session_knowledge_assessments("
                "id,session_id,request_id,transmission_id,assessor_entity_id,stance,confidence,"
                "evidence_report_id,evidence_event_id,rationale,assessed_total_minutes"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "backup-assessment-" + uuid.uuid4().hex, session_id,
                    "backup-assessment-request", transmission_id, brina_id,
                    "believes", 82, "", source_event_id,
                    "Brina conoce directamente el evento y considera consistente el relato.", 480,
                )
            )
            conn.execute(
                "INSERT INTO events(id,session_id,turn_id,external_ref,kind,entity_id,description,"
                "witnesses_json,continuity,importance,status) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    correction_event_id, session_id, "backup-knowledge-correction",
                    "backup-correction", "knowledge", protagonist_id,
                    "El protagonista rectificó su testimonio ante Brina.",
                    json.dumps([protagonist_id, brina_id]), 0, 1, "recorded",
                )
            )
            conn.execute(
                "INSERT INTO session_knowledge_corrections("
                "id,session_id,request_id,original_transmission_id,correction_event_id,"
                "sender_entity_id,recipient_entity_id,correction_kind,replacement_text,"
                "rationale,location,corrected_total_minutes"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    correction_id, session_id, "backup-correction-request",
                    transmission_id, correction_event_id, protagonist_id, brina_id,
                    "corrected", "Vi una marca en el tronco, no en una roca.",
                    "El emisor recordó mal el lugar exacto.", "Claro del bosque", 481,
                )
            )

        backup = client.post(f"/api/sessions/{session_id}/backup")
        assert backup.status_code == 200, backup.text
        backup_name = backup.json()["backup_name"]
        with database.transaction() as conn:
            conn.execute(
                "DELETE FROM session_knowledge_corrections WHERE session_id=?",
                (session_id,),
            )
            conn.execute(
                "DELETE FROM session_knowledge_assessments WHERE session_id=?",
                (session_id,),
            )
            conn.execute(
                "DELETE FROM session_knowledge_transmissions WHERE session_id=?",
                (session_id,),
            )
        with database.connection() as conn:
            assert conn.execute(
                "SELECT 1 FROM session_knowledge_transmissions WHERE id=?",
                (transmission_id,),
            ).fetchone() is None

        restored = client.post(
            f"/api/sessions/{session_id}/restore",
            json={"backup_name": backup_name, "confirmation": "RESTAURAR"},
        )
        assert restored.status_code == 200, restored.text
        with database.connection() as conn:
            row = conn.execute(
                "SELECT source_event_id,communication_event_id,sender_entity_id,recipient_entity_id,"
                "transmission_kind,version_text,parent_transmission_id "
                "FROM session_knowledge_transmissions WHERE id=?",
                (transmission_id,),
            ).fetchone()
        assert row is not None
        assert row["source_event_id"] == source_event_id
        assert row["communication_event_id"] == communication_event_id
        assert row["sender_entity_id"] == protagonist_id
        assert row["recipient_entity_id"] == brina_id
        assert row["transmission_kind"] == "testimony"
        assert row["version_text"] == "Vi una señal reciente en la roca."
        assert row["parent_transmission_id"] == ""
        with database.connection() as conn:
            assessment = conn.execute(
                "SELECT transmission_id,assessor_entity_id,stance,confidence,evidence_event_id,"
                "rationale,assessed_total_minutes FROM session_knowledge_assessments "
                "WHERE session_id=? AND transmission_id=?",
                (session_id, transmission_id),
            ).fetchone()
        assert assessment is not None
        assert assessment["transmission_id"] == transmission_id
        assert assessment["assessor_entity_id"] == brina_id
        assert assessment["stance"] == "believes"
        assert assessment["confidence"] == 82
        assert assessment["evidence_event_id"] == source_event_id
        assert assessment["rationale"].startswith("Brina conoce directamente")
        assert assessment["assessed_total_minutes"] == 480
        with database.connection() as conn:
            correction = conn.execute(
                "SELECT original_transmission_id,correction_event_id,sender_entity_id,"
                "recipient_entity_id,correction_kind,replacement_text,rationale,corrected_total_minutes "
                "FROM session_knowledge_corrections WHERE id=?",
                (correction_id,),
            ).fetchone()
        assert correction is not None
        assert correction["original_transmission_id"] == transmission_id
        assert correction["correction_event_id"] == correction_event_id
        assert correction["sender_entity_id"] == protagonist_id
        assert correction["recipient_entity_id"] == brina_id
        assert correction["correction_kind"] == "corrected"
        assert correction["replacement_text"] == "Vi una marca en el tronco, no en una roca."
        assert correction["corrected_total_minutes"] == 481


def _approve_knowledge_testimony(client, session_id, source_event_id, sender_id, recipient_id, ref, version_text):
    proposal = NarratorResponse(
        narration="Un personaje comunica a otro lo que presenció.",
        events=[EventProposal(
            ref=ref,
            kind="knowledge",
            entity_id=sender_id,
            description=f"{sender_id} comunica su versión a {recipient_id}.",
            witness_ids=[sender_id, recipient_id],
        )],
        knowledge_transmissions=[KnowledgeTransmissionProposal(
            event_ref=ref,
            source_event_id=source_event_id,
            sender_entity_id=sender_id,
            recipient_entity_id=recipient_id,
            transmission_kind="testimony",
            version_text=version_text,
        )],
    )
    turn_id, _, _ = _apply_synthetic_result(session_id, "Le cuento lo que vi.", proposal)
    with database.connection() as conn:
        event = conn.execute(
            "SELECT id FROM events WHERE session_id=? AND turn_id=?",
            (session_id, turn_id),
        ).fetchone()
    assert event is not None
    approved = client.post(
        f"/api/sessions/{session_id}/events/{event['id']}/approve"
    )
    assert approved.status_code == 200, approved.text
    with database.connection() as conn:
        transmission = conn.execute(
            "SELECT id FROM session_knowledge_transmissions "
            "WHERE session_id=? AND communication_event_id=?",
            (session_id, event["id"]),
        ).fetchone()
    assert transmission is not None
    return str(transmission["id"])


def _approve_knowledge_correction(
    client, session_id, original_transmission_id, sender_id, recipient_id,
    ref, correction_kind, rationale, replacement_text="", parent_correction_id="",
):
    proposal = NarratorResponse(
        narration="El emisor corrige o retira una versión que comunicó anteriormente.",
        elapsed_minutes=0,
        events=[EventProposal(
            ref=ref,
            kind="knowledge",
            entity_id=sender_id,
            description=f"{sender_id} rectifica una comunicación anterior a {recipient_id}.",
            witness_ids=[sender_id, recipient_id],
        )],
        knowledge_corrections=[KnowledgeCorrectionProposal(
            event_ref=ref,
            original_transmission_id=original_transmission_id,
            parent_correction_id=parent_correction_id,
            sender_entity_id=sender_id,
            recipient_entity_id=recipient_id,
            correction_kind=correction_kind,
            replacement_text=replacement_text,
            rationale=rationale,
        )],
    )
    turn_id, _, _ = _apply_synthetic_result(
        session_id, "Aclaro lo que dije anteriormente.", proposal
    )
    with database.connection() as conn:
        event = conn.execute(
            "SELECT id,status FROM events WHERE session_id=? AND turn_id=?",
            (session_id, turn_id),
        ).fetchone()
    assert event is not None and event["status"] == "pending"
    approval = client.post(
        f"/api/sessions/{session_id}/events/{event['id']}/approve"
    )
    assert approval.status_code == 200, approval.text
    with database.connection() as conn:
        correction = conn.execute(
            "SELECT id FROM session_knowledge_corrections "
            "WHERE session_id=? AND correction_event_id=?",
            (session_id, event["id"]),
        ).fetchone()
    assert correction is not None
    return str(event["id"]), str(correction["id"]), approval.json()


def test_report_credibility_is_personal_evidence_linked_append_only_and_snapshot_safe():
    with TestClient(app) as client:
        seeded = client.post("/api/demo/seed", json={}).json()
        world_id, session_id = seeded["world_id"], seeded["session_id"]
        ids = _entity_ids_by_name(client, world_id)
        protagonist_id = next(
            value for name, value in ids.items()
            if name.lower() in {"protagonista", "protagonist"}
        )
        brina_id = ids["Brina Solcor"]
        maelis_id = ids["Maelis Orven"]

        source = NarratorResponse(
            narration="El protagonista y Maelis observan la misma marca.",
            events=[EventProposal(
                ref="shared-source-for-credibility",
                kind="clue",
                entity_id=protagonist_id,
                description="Una marca reciente aparece en el tronco.",
                witness_ids=[protagonist_id, maelis_id],
                continuity=True,
                importance=4,
            )],
        )
        source_turn, _, _ = _apply_synthetic_result(
            session_id, "Observo la marca junto a Maelis.", source
        )
        with database.connection() as conn:
            source_event = conn.execute(
                "SELECT id,status FROM events WHERE session_id=? AND turn_id=?",
                (session_id, source_turn),
            ).fetchone()
        assert source_event is not None and source_event["status"] == "recorded"

        first_report_id = _approve_knowledge_testimony(
            client, session_id, source_event["id"], protagonist_id, brina_id,
            "credibility-protagonist-report",
            "Vi una marca reciente y parecía hecha esa misma mañana.",
        )
        second_report_id = _approve_knowledge_testimony(
            client, session_id, source_event["id"], maelis_id, brina_id,
            "credibility-maelis-report",
            "La marca parecía antigua y estaba cubierta parcialmente por musgo.",
        )

        payload = {
            "request_id": "brina-assessment-contradiction-001",
            "assessor_entity_id": brina_id,
            "stance": "contradicts",
            "confidence": 24,
            "evidence_report_id": second_report_id,
            "evidence_event_id": "",
            "rationale": "Brina recibió dos testimonios incompatibles sobre la antigüedad de la misma marca.",
        }
        response = client.post(
            f"/api/sessions/{session_id}/knowledge-reports/{first_report_id}/assessments",
            json=payload,
        )
        assert response.status_code == 200, response.text
        assert response.json()["replayed"] is False

        replay = client.post(
            f"/api/sessions/{session_id}/knowledge-reports/{first_report_id}/assessments",
            json=payload,
        )
        assert replay.status_code == 200, replay.text
        assert replay.json()["replayed"] is True

        with database.connection() as conn:
            _, brina_perception = _entity_perception_context(conn, session_id, brina_id)
            _, maelis_perception = _entity_perception_context(conn, session_id, maelis_id)
            source_status = conn.execute(
                "SELECT status FROM events WHERE id=?", (source_event["id"],)
            ).fetchone()["status"]
            report_text = conn.execute(
                "SELECT version_text FROM session_knowledge_transmissions WHERE id=?",
                (first_report_id,),
            ).fetchone()["version_text"]
            assessment_count = conn.execute(
                "SELECT COUNT(*) AS n FROM session_knowledge_assessments "
                "WHERE session_id=? AND transmission_id=?",
                (session_id, first_report_id),
            ).fetchone()["n"]

        first_report = next(
            item for item in brina_perception["knowledge_reports"]
            if item["transmission_id"] == first_report_id
        )
        assert first_report["epistemic_status"] == "reported_not_verified"
        assert first_report["assessment"]["stance"] == "contradicts"
        assert first_report["assessment"]["confidence"] == 24
        assert first_report["assessment"]["assessed_correction_id"] == ""
        assert first_report["assessment"]["evidence_correction_id"] == ""
        assert first_report["assessment"]["version_refs_exact"] is True
        assert len(first_report["assessment_history"]) == 1
        assert len(brina_perception["knowledge_comparisons"]) == 1
        comparison = brina_perception["knowledge_comparisons"][0]
        assert comparison["comparison_status"] == "personally_assessed"
        assert comparison["assessment_is_current"] is True
        assert comparison["assessment"]["stance"] == "contradicts"
        assert {comparison["left_report_id"], comparison["right_report_id"]} == {
            first_report_id, second_report_id
        }
        assert comparison["epistemic_status"] == "reported_not_verified"
        assert maelis_perception["knowledge_reports"] == []
        assert source_status == "recorded"
        assert report_text == "Vi una marca reciente y parecía hecha esa misma mañana."
        assert assessment_count == 1

        with database.transaction() as conn:
            snapshot = main_module.capture_turn_state(conn, session_id)
            conn.execute(
                "DELETE FROM session_knowledge_assessments WHERE session_id=?",
                (session_id,),
            )
            main_module.restore_turn_state(conn, session_id, snapshot)
            restored = conn.execute(
                "SELECT COUNT(*) AS n FROM session_knowledge_assessments "
                "WHERE session_id=? AND transmission_id=?",
                (session_id, first_report_id),
            ).fetchone()["n"]
        assert restored == 1

        # A later correction changes the current pair. The earlier judgement
        # remains historical and must not appear as a current contradiction.
        _approve_knowledge_correction(
            client, session_id, first_report_id, protagonist_id, brina_id,
            "credibility-report-corrected", "corrected",
            "Al revisar el lugar, precisé la antigüedad de la marca.",
            "La marca tenía varios días, no era de esa misma mañana.",
        )
        with database.connection() as conn:
            _, after_correction = _entity_perception_context(conn, session_id, brina_id)
        updated_comparison = after_correction["knowledge_comparisons"][0]
        assert updated_comparison["comparison_status"] == "needs_reassessment"
        assert updated_comparison["assessment_is_current"] is False
        assert updated_comparison["assessment"]["stance"] == "contradicts"


def test_report_comparison_keeps_the_exact_corrections_it_compared():
    with TestClient(app) as client:
        seeded = client.post("/api/demo/seed", json={}).json()
        world_id, session_id = seeded["world_id"], seeded["session_id"]
        ids = _entity_ids_by_name(client, world_id)
        protagonist_id = next(
            value for name, value in ids.items()
            if name.lower() in {"protagonista", "protagonist"}
        )
        brina_id = ids["Brina Solcor"]
        maelis_id = ids["Maelis Orven"]

        source = NarratorResponse(
            narration="El protagonista y Maelis observan la misma marca.",
            events=[EventProposal(
                ref="version-comparison-source",
                kind="clue",
                entity_id=protagonist_id,
                description="Una marca aparece en el tronco del árbol.",
                witness_ids=[protagonist_id, maelis_id],
                continuity=True,
                importance=4,
            )],
        )
        source_turn, _, _ = _apply_synthetic_result(
            session_id, "Observo la marca con Maelis.", source
        )
        with database.connection() as conn:
            source_event = conn.execute(
                "SELECT id,status FROM events WHERE session_id=? AND turn_id=?",
                (session_id, source_turn),
            ).fetchone()
        assert source_event is not None and source_event["status"] == "recorded"

        first_report_id = _approve_knowledge_testimony(
            client, session_id, source_event["id"], protagonist_id, brina_id,
            "version-comparison-first-report",
            "Vi una marca reciente en el tronco.",
        )
        second_report_id = _approve_knowledge_testimony(
            client, session_id, source_event["id"], maelis_id, brina_id,
            "version-comparison-second-report",
            "La marca parecía antigua y estaba cubierta de musgo.",
        )
        first_correction_text = "Rectifico: la marca estaba en la corteza exterior, no en el tronco central."
        _, first_correction_id, _ = _approve_knowledge_correction(
            client, session_id, first_report_id, protagonist_id, brina_id,
            "version-comparison-first-correction", "corrected",
            "Al observar mejor la marca, preciso su ubicación.",
            first_correction_text,
        )
        evidence_correction_text = "Rectifico: la marca era antigua, pero el musgo solo cubría un borde."
        _, evidence_correction_id, _ = _approve_knowledge_correction(
            client, session_id, second_report_id, maelis_id, brina_id,
            "version-comparison-evidence-correction", "corrected",
            "Maelis precisa el estado de conservación de la marca.",
            evidence_correction_text,
        )

        payload = {
            "request_id": "version-comparison-brina-001",
            "assessor_entity_id": brina_id,
            "stance": "contradicts",
            "confidence": 36,
            "evidence_report_id": second_report_id,
            "evidence_event_id": "",
            "assessed_correction_id": first_correction_id,
            "evidence_correction_id": evidence_correction_id,
            "rationale": "Brina compara las dos versiones corregidas que recibió sobre la misma marca.",
        }
        compared = client.post(
            f"/api/sessions/{session_id}/knowledge-reports/{first_report_id}/assessments",
            json=payload,
        )
        assert compared.status_code == 200, compared.text
        stored = compared.json()["assessment"]
        assert stored["assessed_correction_id"] == first_correction_id
        assert stored["evidence_correction_id"] == evidence_correction_id
        assert stored["version_refs_exact"] == 1

        # The evidence sender later adds another correction. The old assessment
        # must continue to refer to the exact version Brina compared before.
        newest_evidence_text = "Rectifico de nuevo: la marca era antigua y el musgo estaba solo en el borde inferior."
        _, newest_evidence_correction_id, _ = _approve_knowledge_correction(
            client, session_id, second_report_id, maelis_id, brina_id,
            "version-comparison-evidence-correction-2", "corrected",
            "Maelis revisa el detalle una segunda vez.",
            newest_evidence_text,
            parent_correction_id=evidence_correction_id,
        )

        with database.connection() as conn:
            _, brina_perception = _entity_perception_context(conn, session_id, brina_id)
        first_report = next(
            item for item in brina_perception["knowledge_reports"]
            if item["transmission_id"] == first_report_id
        )
        second_report = next(
            item for item in brina_perception["knowledge_reports"]
            if item["transmission_id"] == second_report_id
        )
        assessment = first_report["assessment"]
        assert assessment["stance"] == "contradicts"
        assert assessment["assessed_correction_id"] == first_correction_id
        assert assessment["evidence_correction_id"] == evidence_correction_id
        assert assessment["assessed_version_text"] == first_correction_text
        assert assessment["evidence_version_text"] == evidence_correction_text
        assert second_report["correction"]["correction_id"] == newest_evidence_correction_id
        assert second_report["current_reported_version"] == newest_evidence_text
        historical_replay = client.post(
            f"/api/sessions/{session_id}/knowledge-reports/{first_report_id}/assessments",
            json=payload,
        )
        assert historical_replay.status_code == 200, historical_replay.text
        assert historical_replay.json()["replayed"] is True
        assert historical_replay.json()["assessment"]["evidence_correction_id"] == evidence_correction_id
        assert first_report["epistemic_status"] == "reported_not_verified"
        assert second_report["epistemic_status"] == "reported_not_verified"

        with database.transaction() as conn:
            snapshot = main_module.capture_turn_state(conn, session_id)
            conn.execute(
                "DELETE FROM session_knowledge_assessments WHERE session_id=?",
                (session_id,),
            )
            main_module.restore_turn_state(conn, session_id, snapshot)
            restored_assessment = conn.execute(
                "SELECT assessed_correction_id,evidence_correction_id,version_refs_exact "
                "FROM session_knowledge_assessments WHERE session_id=? AND request_id=?",
                (session_id, payload["request_id"]),
            ).fetchone()
        assert restored_assessment is not None
        assert restored_assessment["assessed_correction_id"] == first_correction_id
        assert restored_assessment["evidence_correction_id"] == evidence_correction_id
        assert restored_assessment["version_refs_exact"] == 1

        stale_comparison = {
            **payload,
            "request_id": "version-comparison-brina-stale-evidence",
            "evidence_correction_id": evidence_correction_id,
        }
        stale = client.post(
            f"/api/sessions/{session_id}/knowledge-reports/{first_report_id}/assessments",
            json=stale_comparison,
        )
        assert stale.status_code == 409
        assert "versión usada como evidencia cambió" in stale.json()["detail"]

        stale_target = {
            **payload,
            "request_id": "version-comparison-brina-stale-target",
            "assessed_correction_id": "",
        }
        stale_target_response = client.post(
            f"/api/sessions/{session_id}/knowledge-reports/{first_report_id}/assessments",
            json=stale_target,
        )
        assert stale_target_response.status_code == 409
        assert "versión que intentas valorar" in stale_target_response.json()["detail"]


def test_contradiction_requires_two_live_reports_from_different_senders():
    with TestClient(app) as client:
        seeded = client.post("/api/demo/seed", json={}).json()
        world_id, session_id = seeded["world_id"], seeded["session_id"]
        ids = _entity_ids_by_name(client, world_id)
        protagonist_id = next(
            value for name, value in ids.items()
            if name.lower() in {"protagonista", "protagonist"}
        )
        brina_id = ids["Brina Solcor"]
        source_event_id = _record_source_event(
            session_id, protagonist_id, "same-sender-comparison-source"
        )
        first_report_id = _approve_knowledge_testimony(
            client, session_id, source_event_id, protagonist_id, brina_id,
            "same-sender-comparison-first", "La marca parecía reciente.",
        )
        second_report_id = _approve_knowledge_testimony(
            client, session_id, source_event_id, protagonist_id, brina_id,
            "same-sender-comparison-second", "La marca parecía antigua.",
        )

        same_sender = client.post(
            f"/api/sessions/{session_id}/knowledge-reports/{first_report_id}/assessments",
            json={
                "request_id": "same-sender-contradiction-assessment",
                "assessor_entity_id": brina_id,
                "stance": "contradicts",
                "confidence": 50,
                "evidence_report_id": second_report_id,
                "rationale": "No se debe atribuir una contradicción entre emisores distintos cuando ambos informes proceden de la misma persona.",
            },
        )
        assert same_sender.status_code == 422
        with database.connection() as conn:
            count = conn.execute(
                "SELECT COUNT(*) AS n FROM session_knowledge_assessments WHERE session_id=?",
                (session_id,),
            ).fetchone()["n"]
        assert count == 0


def test_report_comparison_candidates_exclude_retracted_versions():
    with TestClient(app) as client:
        seeded = client.post("/api/demo/seed", json={}).json()
        world_id, session_id = seeded["world_id"], seeded["session_id"]
        ids = _entity_ids_by_name(client, world_id)
        protagonist_id = next(
            value for name, value in ids.items()
            if name.lower() in {"protagonista", "protagonist"}
        )
        brina_id = ids["Brina Solcor"]
        maelis_id = ids["Maelis Orven"]
        source = NarratorResponse(
            narration="Dos personajes presencian el mismo rastro.",
            events=[EventProposal(
                ref="retracted-comparison-source",
                kind="clue",
                entity_id=protagonist_id,
                description="Un rastro cruza el barro.",
                witness_ids=[protagonist_id, maelis_id],
            )],
        )
        turn_id, _, _ = _apply_synthetic_result(
            session_id, "Observo el rastro con Maelis.", source
        )
        with database.connection() as conn:
            source_event = conn.execute(
                "SELECT id FROM events WHERE session_id=? AND turn_id=? AND status='recorded'",
                (session_id, turn_id),
            ).fetchone()
        assert source_event is not None
        first_report_id = _approve_knowledge_testimony(
            client, session_id, source_event["id"], protagonist_id, brina_id,
            "retracted-comparison-first", "El rastro parecía reciente.",
        )
        second_report_id = _approve_knowledge_testimony(
            client, session_id, source_event["id"], maelis_id, brina_id,
            "retracted-comparison-second", "El rastro parecía antiguo.",
        )
        with database.connection() as conn:
            _, before = _entity_perception_context(conn, session_id, brina_id)
        assert len(before["knowledge_comparisons"]) == 1

        _approve_knowledge_correction(
            client, session_id, first_report_id, protagonist_id, brina_id,
            "retracted-comparison-withdrawal", "retracted",
            "Retiro mi estimación porque no puedo sostenerla.",
        )
        with database.connection() as conn:
            _, after = _entity_perception_context(conn, session_id, brina_id)
        assert after["knowledge_comparisons"] == []
        withdrawn = next(
            report for report in after["knowledge_reports"]
            if report["transmission_id"] == first_report_id
        )
        assert withdrawn["report_status"] == "retracted"

def test_assessment_rejects_reports_or_evidence_the_character_does_not_know():
    with TestClient(app) as client:
        seeded = client.post("/api/demo/seed", json={}).json()
        world_id, session_id = seeded["world_id"], seeded["session_id"]
        ids = _entity_ids_by_name(client, world_id)
        protagonist_id = next(
            value for name, value in ids.items()
            if name.lower() in {"protagonista", "protagonist"}
        )
        brina_id = ids["Brina Solcor"]
        maelis_id = ids["Maelis Orven"]
        source_event_id = _record_source_event(
            session_id, protagonist_id, "assessment-private-source"
        )
        report_id = _approve_knowledge_testimony(
            client, session_id, source_event_id, protagonist_id, brina_id,
            "assessment-private-report",
            "Vi una señal junto al sendero.",
        )

        wrong_recipient = client.post(
            f"/api/sessions/{session_id}/knowledge-reports/{report_id}/assessments",
            json={
                "request_id": "maelis-cannot-assess-brina-report",
                "assessor_entity_id": maelis_id,
                "stance": "believes",
                "confidence": 90,
                "evidence_event_id": source_event_id,
                "rationale": "Maelis intenta evaluar un informe que nunca recibió.",
            },
        )
        assert wrong_recipient.status_code == 404

        unknown_evidence = client.post(
            f"/api/sessions/{session_id}/knowledge-reports/{report_id}/assessments",
            json={
                "request_id": "brina-cannot-use-unseen-event",
                "assessor_entity_id": brina_id,
                "stance": "contradicts",
                "confidence": 10,
                "evidence_event_id": source_event_id,
                "rationale": "La evidencia solo la presenció el protagonista.",
            },
        )
        assert unknown_evidence.status_code == 422
        with database.connection() as conn:
            count = conn.execute(
                "SELECT COUNT(*) AS n FROM session_knowledge_assessments WHERE session_id=?",
                (session_id,),
            ).fetchone()["n"]
        assert count == 0

def test_npc_correction_is_approval_gated_personal_and_preserves_original_history(monkeypatch):
    planned_calls = []

    def record_planning_call(conn, session_id, current_total_minutes):
        planned_calls.append((session_id, current_total_minutes))
        return 3

    with TestClient(app) as client:
        seeded = client.post("/api/demo/seed", json={}).json()
        world_id, session_id = seeded["world_id"], seeded["session_id"]
        ids = _entity_ids_by_name(client, world_id)
        protagonist_id = next(
            value for name, value in ids.items()
            if name.lower() in {"protagonista", "protagonist"}
        )
        brina_id = ids["Brina Solcor"]
        source_event_id = _record_source_event(
            session_id, protagonist_id, "correction-source-event"
        )
        original_text = "Vi una señal reciente en la roca."
        report_id = _approve_knowledge_testimony(
            client, session_id, source_event_id, protagonist_id, brina_id,
            "correction-original-testimony", original_text,
        )
        maelis_report_id = _approve_knowledge_testimony(
            client, session_id, source_event_id, protagonist_id, ids["Maelis Orven"],
            "correction-other-recipient-testimony",
            "El protagonista vio una señal, pero no habló de su ubicación exacta.",
        )

        with database.connection() as conn:
            original_before = conn.execute(
                "SELECT version_text,source_event_id,communication_event_id "
                "FROM session_knowledge_transmissions WHERE id=?",
                (report_id,),
            ).fetchone()
            clock_before = conn.execute(
                "SELECT day,minute_of_day FROM sessions WHERE id=?",
                (session_id,),
            ).fetchone()
        assert original_before is not None

        corrected_text = "Me equivoqué: la señal estaba en el tronco, no en una roca."
        proposal = NarratorResponse(
            narration="El protagonista aclara a Brina que describió mal la ubicación de la señal.",
            elapsed_minutes=0,
            events=[EventProposal(
                ref="correction-event-gated",
                kind="knowledge",
                entity_id=protagonist_id,
                description="El protagonista corrige su testimonio anterior ante Brina.",
                witness_ids=[protagonist_id, brina_id],
            )],
            knowledge_corrections=[KnowledgeCorrectionProposal(
                event_ref="correction-event-gated",
                original_transmission_id=report_id,
                sender_entity_id=protagonist_id,
                recipient_entity_id=brina_id,
                correction_kind="corrected",
                replacement_text=corrected_text,
                rationale="El emisor reconoce que recordó mal el soporte donde estaba la señal.",
            )],
        )
        turn_id, _, _ = _apply_synthetic_result(
            session_id, "Corrijo lo que le conté a Brina.", proposal
        )
        with database.connection() as conn:
            event = conn.execute(
                "SELECT id,status FROM events WHERE session_id=? AND turn_id=?",
                (session_id, turn_id),
            ).fetchone()
            count_before_approval = conn.execute(
                "SELECT COUNT(*) AS n FROM session_knowledge_corrections "
                "WHERE session_id=?",
                (session_id,),
            ).fetchone()["n"]
        assert event is not None and event["status"] == "pending"
        assert count_before_approval == 0

        pending_state = client.get(f"/api/sessions/{session_id}/state").json()
        pending_item = next(
            item for item in pending_state["pending_events"]
            if item["id"] == event["id"]
        )
        pending_proposal = pending_item["knowledge_correction_proposals"][0]
        assert pending_proposal["original_transmission_id"] == report_id
        assert pending_proposal["correction_kind"] == "corrected"
        assert pending_proposal["replacement_text"] == corrected_text

        monkeypatch.setattr(
            main_module, "plan_autonomous_behavior_agendas", record_planning_call
        )
        approval = client.post(
            f"/api/sessions/{session_id}/events/{event['id']}/approve"
        )
        assert approval.status_code == 200, approval.text
        assert len(approval.json()["knowledge_corrections"]) == 1
        assert approval.json()["planned_activities"] == 3

        with database.connection() as conn:
            clock_after = conn.execute(
                "SELECT day,minute_of_day FROM sessions WHERE id=?",
                (session_id,),
            ).fetchone()
            original_after = conn.execute(
                "SELECT version_text,source_event_id,communication_event_id "
                "FROM session_knowledge_transmissions WHERE id=?",
                (report_id,),
            ).fetchone()
            brina_conditions, brina_perception = _entity_perception_context(conn, session_id, brina_id)
            _, maelis_perception = _entity_perception_context(
                conn, session_id, ids["Maelis Orven"]
            )
            correction_count = conn.execute(
                "SELECT COUNT(*) AS n FROM session_knowledge_corrections "
                "WHERE session_id=? AND original_transmission_id=?",
                (session_id, report_id),
            ).fetchone()["n"]

        assert (clock_after["day"], clock_after["minute_of_day"]) == (
            clock_before["day"], clock_before["minute_of_day"]
        )
        assert planned_calls and planned_calls[-1][0] == session_id
        assert original_after["version_text"] == original_text
        assert original_after["source_event_id"] == original_before["source_event_id"]
        assert original_after["communication_event_id"] == original_before["communication_event_id"]
        assert correction_count == 1
        corrected_report = next(
            item for item in brina_perception["knowledge_reports"]
            if item["transmission_id"] == report_id
        )
        assert corrected_report["reported_version"] == original_text
        assert corrected_report["report_status"] == "corrected"
        assert corrected_report["current_reported_version"] == corrected_text
        assert corrected_report["correction"]["rationale"].startswith("El emisor reconoce")
        assert corrected_report["epistemic_status"] == "reported_not_verified"
        assert brina_conditions.get("received_report_corrected:" + report_id) is True
        maelis_report = next(
            item for item in maelis_perception["knowledge_reports"]
            if item["transmission_id"] == maelis_report_id
        )
        assert maelis_report["report_status"] == "active"
        assert maelis_report["correction"] is None

        with database.transaction() as conn:
            snapshot = main_module.capture_turn_state(conn, session_id)
            conn.execute(
                "DELETE FROM session_knowledge_corrections WHERE session_id=?",
                (session_id,),
            )
            main_module.restore_turn_state(conn, session_id, snapshot)
            restored = conn.execute(
                "SELECT COUNT(*) AS n FROM session_knowledge_corrections "
                "WHERE session_id=? AND original_transmission_id=?",
                (session_id, report_id),
            ).fetchone()["n"]
        assert restored == 1


def test_correction_chain_migration_upgrades_legacy_table_without_parent_column():
    from canon_manager.db import Database, SCHEMA

    with tempfile.TemporaryDirectory(prefix="canon-correction-migration-") as directory:
        path = Path(directory) / "legacy.sqlite3"
        legacy_schema = SCHEMA.replace(
            "  parent_correction_id TEXT NOT NULL DEFAULT '',\n  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,\n  UNIQUE(session_id, request_id),\n  UNIQUE(session_id, communication_event_id, recipient_entity_id),",
            "  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,\n  UNIQUE(session_id, request_id),\n  UNIQUE(session_id, communication_event_id, recipient_entity_id),",
        ).replace(
            "  parent_correction_id TEXT REFERENCES session_knowledge_corrections(id) ON DELETE RESTRICT,\n",
            "",
        ).replace(
            "  assessed_correction_id TEXT NOT NULL DEFAULT '',\n  evidence_correction_id TEXT NOT NULL DEFAULT '',\n  version_refs_exact INTEGER NOT NULL DEFAULT 1 CHECK(version_refs_exact IN (0,1)),\n",
            "",
        ).replace(
            "  UNIQUE(session_id, request_id),\n  CHECK(sender_entity_id <> recipient_entity_id),",
            "  UNIQUE(session_id, request_id),\n  UNIQUE(session_id, original_transmission_id),\n  CHECK(sender_entity_id <> recipient_entity_id),",
        )
        connection = __import__("sqlite3").connect(str(path))
        try:
            connection.executescript(legacy_schema)
        finally:
            connection.close()

        Database(str(path)).initialize()
        with Database(str(path)).connection() as conn:
            columns = {row["name"] for row in conn.execute(
                "PRAGMA table_info(session_knowledge_corrections)"
            ).fetchall()}
            indexes = {row["name"] for row in conn.execute(
                "PRAGMA index_list(session_knowledge_corrections)"
            ).fetchall()}
            assessment_columns = {row["name"] for row in conn.execute(
                "PRAGMA table_info(session_knowledge_assessments)"
            ).fetchall()}
            legacy_assessment_version_flag = conn.execute(
                "SELECT dflt_value FROM pragma_table_info('session_knowledge_assessments') "
                "WHERE name='version_refs_exact'"
            ).fetchone()["dflt_value"]
        assert "parent_correction_id" in columns
        assert "assessed_correction_id" in assessment_columns
        assert "evidence_correction_id" in assessment_columns
        assert legacy_assessment_version_flag == "0"
        with Database(str(path)).connection() as conn:
            transmission_columns = {row["name"] for row in conn.execute(
                "PRAGMA table_info(session_knowledge_transmissions)"
            ).fetchall()}
        assert "parent_correction_id" in transmission_columns
        assert "idx_knowledge_corrections_root" in indexes
        assert "idx_knowledge_corrections_child" in indexes


def _approve_knowledge_rumor(
    client, session_id, source_event_id, parent_transmission_id,
    sender_id, recipient_id, ref, version_text, parent_correction_id="",
):
    proposal = NarratorResponse(
        narration="Un personaje retransmite a otro una versión que recibió previamente.",
        elapsed_minutes=0,
        events=[EventProposal(
            ref=ref,
            kind="rumor",
            entity_id=sender_id,
            description=f"{sender_id} retransmite una versión recibida a {recipient_id}.",
            witness_ids=[sender_id, recipient_id],
        )],
        knowledge_transmissions=[KnowledgeTransmissionProposal(
            event_ref=ref,
            source_event_id=source_event_id,
            sender_entity_id=sender_id,
            recipient_entity_id=recipient_id,
            transmission_kind="rumor",
            version_text=version_text,
            parent_transmission_id=parent_transmission_id,
            parent_correction_id=parent_correction_id,
        )],
    )
    turn_id, _, notes = _apply_synthetic_result(
        session_id, "Le retransmito lo que me contaron.", proposal
    )
    with database.connection() as conn:
        event = conn.execute(
            "SELECT id,status FROM events WHERE session_id=? AND turn_id=?",
            (session_id, turn_id),
        ).fetchone()
    assert event is not None and event["status"] == "pending", notes
    approved = client.post(
        f"/api/sessions/{session_id}/events/{event['id']}/approve"
    )
    assert approved.status_code == 200, approved.text
    with database.connection() as conn:
        transmission = conn.execute(
            "SELECT id,parent_transmission_id,parent_correction_id FROM session_knowledge_transmissions "
            "WHERE session_id=? AND communication_event_id=?",
            (session_id, event["id"]),
        ).fetchone()
    assert transmission is not None
    assert transmission["parent_transmission_id"] == parent_transmission_id
    assert transmission["parent_correction_id"] == parent_correction_id
    return str(transmission["id"])


def test_recipient_can_explicitly_retransmit_the_exact_approved_correction():
    with TestClient(app) as client:
        seeded = client.post("/api/demo/seed", json={}).json()
        world_id, session_id = seeded["world_id"], seeded["session_id"]
        ids = _entity_ids_by_name(client, world_id)
        protagonist_id = next(
            value for name, value in ids.items()
            if name.lower() in {"protagonista", "protagonist"}
        )
        brina_id = ids["Brina Solcor"]
        maelis_id = ids["Maelis Orven"]
        source_event_id = _record_source_event(
            session_id, protagonist_id, "corrected-report-relay-source"
        )
        original_text = "Vi una señal en la roca."
        report_id = _approve_knowledge_testimony(
            client, session_id, source_event_id, protagonist_id, brina_id,
            "corrected-report-relay-origin", original_text,
        )
        corrected_text = "Rectifico: la señal estaba en el tronco, no en una roca."
        _, correction_id, correction_approval = _approve_knowledge_correction(
            client, session_id, report_id, protagonist_id, brina_id,
            "corrected-report-relay-correction", "corrected",
            "Al revisar el lugar, identifiqué mejor el soporte de la señal.",
            corrected_text,
        )
        assert correction_approval["knowledge_corrections"][0]["correction_id"] == correction_id

        relay_text = "El protagonista corrigió su informe: la señal estaba en el tronco, no en una roca."
        relay_id = _approve_knowledge_rumor(
            client, session_id, source_event_id, report_id,
            brina_id, maelis_id, "corrected-report-relay-to-maelis",
            relay_text, parent_correction_id=correction_id,
        )

        with database.transaction() as conn:
            transmission = conn.execute(
                "SELECT parent_transmission_id,parent_correction_id,version_text "
                "FROM session_knowledge_transmissions WHERE id=?",
                (relay_id,),
            ).fetchone()
            _, brina_perception = _entity_perception_context(conn, session_id, brina_id)
            _, maelis_perception = _entity_perception_context(conn, session_id, maelis_id)
            snapshot = main_module.capture_turn_state(conn, session_id)
            main_module.restore_turn_state(conn, session_id, snapshot)
            restored = conn.execute(
                "SELECT parent_transmission_id,parent_correction_id,version_text "
                "FROM session_knowledge_transmissions WHERE id=?",
                (relay_id,),
            ).fetchone()

        brina_report = next(
            item for item in brina_perception["knowledge_reports"]
            if item["transmission_id"] == report_id
        )
        maelis_report = next(
            item for item in maelis_perception["knowledge_reports"]
            if item["transmission_id"] == relay_id
        )
        assert brina_report["report_status"] == "corrected"
        assert brina_report["current_reported_version"] == corrected_text
        assert maelis_report["parent_transmission_id"] == report_id
        assert maelis_report["parent_correction_id"] == correction_id
        assert maelis_report["report_status"] == "active"
        assert maelis_report["reported_version"] == relay_text
        assert maelis_report["current_reported_version"] == relay_text
        assert maelis_report["epistemic_status"] == "reported_not_verified"
        assert maelis_report["originator_entity_id"] == protagonist_id
        assert maelis_report["relay_count"] == 1
        assert maelis_report["provenance_complete"] is True
        assert [item["version_text"] for item in maelis_report["provenance_chain"]] == [
            original_text, relay_text
        ]
        assert maelis_report["provenance_chain"][1]["parent_correction_id"] == correction_id
        assert transmission["parent_correction_id"] == correction_id
        assert restored["parent_correction_id"] == correction_id
        assert restored["version_text"] == relay_text


def test_relay_cannot_hide_a_correction_or_forward_a_retracted_version():
    with TestClient(app) as client:
        seeded = client.post("/api/demo/seed", json={}).json()
        world_id, session_id = seeded["world_id"], seeded["session_id"]
        ids = _entity_ids_by_name(client, world_id)
        protagonist_id = next(
            value for name, value in ids.items()
            if name.lower() in {"protagonista", "protagonist"}
        )
        brina_id = ids["Brina Solcor"]
        maelis_id = ids["Maelis Orven"]
        source_event_id = _record_source_event(
            session_id, protagonist_id, "corrected-report-relay-guard-source"
        )
        report_id = _approve_knowledge_testimony(
            client, session_id, source_event_id, protagonist_id, brina_id,
            "corrected-report-relay-guard-origin", "Vi una marca en la puerta.",
        )
        _, correction_id, _ = _approve_knowledge_correction(
            client, session_id, report_id, protagonist_id, brina_id,
            "corrected-report-relay-guard-correction", "corrected",
            "Ajusto la ubicación de la marca.",
            "La marca estaba en el marco de la puerta.",
        )

        hidden_correction = NarratorResponse(
            narration="Brina intenta retransmitir como original una versión que recibió corregida.",
            elapsed_minutes=0,
            events=[EventProposal(
                ref="relay-without-correction-ref",
                kind="rumor",
                entity_id=brina_id,
                description="Brina reenvía sin identificar la corrección recibida.",
                witness_ids=[brina_id, maelis_id],
            )],
            knowledge_transmissions=[KnowledgeTransmissionProposal(
                event_ref="relay-without-correction-ref",
                source_event_id=source_event_id,
                sender_entity_id=brina_id,
                recipient_entity_id=maelis_id,
                transmission_kind="rumor",
                version_text="La marca estaba en el marco de la puerta.",
                parent_transmission_id=report_id,
            )],
        )
        _, _, hidden_notes = _apply_synthetic_result(
            session_id, "Reenvío el informe sin indicar la rectificación.", hidden_correction
        )
        assert any("parent_correction_id exacto" in note for note in hidden_notes)

        _, retraction_id, _ = _approve_knowledge_correction(
            client, session_id, report_id, protagonist_id, brina_id,
            "corrected-report-relay-retraction", "retracted",
            "Retiro mi afirmación porque no puedo sostenerla.",
            parent_correction_id=correction_id,
        )
        withdrawn = NarratorResponse(
            narration="Brina intenta reenviar una versión que el emisor ya retiró.",
            elapsed_minutes=0,
            events=[EventProposal(
                ref="relay-retracted-source",
                kind="rumor",
                entity_id=brina_id,
                description="Brina intenta retransmitir una afirmación retirada.",
                witness_ids=[brina_id, maelis_id],
            )],
            knowledge_transmissions=[KnowledgeTransmissionProposal(
                event_ref="relay-retracted-source",
                source_event_id=source_event_id,
                sender_entity_id=brina_id,
                recipient_entity_id=maelis_id,
                transmission_kind="rumor",
                version_text="La marca estaba en el marco de la puerta.",
                parent_transmission_id=report_id,
                parent_correction_id=retraction_id,
            )],
        )
        _, _, withdrawn_notes = _apply_synthetic_result(
            session_id, "Intento retransmitir una versión retirada.", withdrawn
        )
        assert any("emisor original retiró" in note for note in withdrawn_notes)


def test_npc_can_correct_its_own_retransmitted_rumor_without_rewriting_provenance():
    with TestClient(app) as client:
        seeded = client.post("/api/demo/seed", json={}).json()
        world_id, session_id = seeded["world_id"], seeded["session_id"]
        ids = _entity_ids_by_name(client, world_id)
        protagonist_id = next(
            value for name, value in ids.items()
            if name.lower() in {"protagonista", "protagonist"}
        )
        brina_id = ids["Brina Solcor"]
        maelis_id = ids["Maelis Orven"]
        source_event_id = _record_source_event(
            session_id, protagonist_id, "rumor-correction-source"
        )
        original_text = "Vi una marca reciente en el tronco."
        origin_report_id = _approve_knowledge_testimony(
            client, session_id, source_event_id, protagonist_id, brina_id,
            "rumor-correction-origin-report", original_text,
        )
        relay_text = "El protagonista dijo que la marca estaba en el roble."
        relay_report_id = _approve_knowledge_rumor(
            client, session_id, source_event_id, origin_report_id,
            brina_id, maelis_id, "rumor-correction-relay-report", relay_text,
        )

        corrected_text = "Corrijo mi retransmisión: el protagonista habló de un tronco, no de un roble."
        proposal = NarratorResponse(
            narration="Brina rectifica ante Maelis la versión que ella misma retransmitió.",
            elapsed_minutes=0,
            events=[EventProposal(
                ref="rumor-correction-event",
                kind="rumor",
                entity_id=brina_id,
                description="Brina corrige el rumor que había retransmitido a Maelis.",
                witness_ids=[brina_id, maelis_id],
            )],
            knowledge_corrections=[KnowledgeCorrectionProposal(
                event_ref="rumor-correction-event",
                original_transmission_id=relay_report_id,
                parent_correction_id="",
                sender_entity_id=brina_id,
                recipient_entity_id=maelis_id,
                correction_kind="corrected",
                replacement_text=corrected_text,
                rationale="Brina reconoce que cambió accidentalmente el tipo de árbol al repetir el relato.",
            )],
        )
        turn_id, _, notes = _apply_synthetic_result(
            session_id, "Corrijo lo que le dije a Maelis.", proposal
        )
        with database.connection() as conn:
            event = conn.execute(
                "SELECT id,status,kind FROM events WHERE session_id=? AND turn_id=?",
                (session_id, turn_id),
            ).fetchone()
        assert event is not None and event["status"] == "pending", notes
        assert event["kind"] == "rumor"
        approval = client.post(
            f"/api/sessions/{session_id}/events/{event['id']}/approve"
        )
        assert approval.status_code == 200, approval.text
        assert len(approval.json()["knowledge_corrections"]) == 1
        first_correction_id = approval.json()["knowledge_corrections"][0]["correction_id"]

        final_text = "Preciso aún más: era el tronco de un árbol junto al sendero, no el roble."
        second_proposal = NarratorResponse(
            narration="Brina vuelve a precisar la versión que había retransmitido a Maelis.",
            elapsed_minutes=0,
            events=[EventProposal(
                ref="rumor-correction-second-event",
                kind="rumor",
                entity_id=brina_id,
                description="Brina emite una segunda precisión sobre el rumor que comunicó a Maelis.",
                witness_ids=[brina_id, maelis_id],
            )],
            knowledge_corrections=[KnowledgeCorrectionProposal(
                event_ref="rumor-correction-second-event",
                original_transmission_id=relay_report_id,
                parent_correction_id=first_correction_id,
                sender_entity_id=brina_id,
                recipient_entity_id=maelis_id,
                correction_kind="corrected",
                replacement_text=final_text,
                rationale="Brina recuerda la ubicación con mayor precisión y corrige su propia rectificación anterior.",
            )],
        )
        second_turn, _, second_notes = _apply_synthetic_result(
            session_id, "Preciso la corrección que ya le comuniqué a Maelis.", second_proposal
        )
        with database.connection() as conn:
            second_event = conn.execute(
                "SELECT id,status,kind FROM events WHERE session_id=? AND turn_id=?",
                (session_id, second_turn),
            ).fetchone()
        assert second_event is not None and second_event["status"] == "pending", second_notes
        assert second_event["kind"] == "rumor"
        second_approval = client.post(
            f"/api/sessions/{session_id}/events/{second_event['id']}/approve"
        )
        assert second_approval.status_code == 200, second_approval.text
        assert second_approval.json()["knowledge_corrections"][0]["parent_correction_id"] == first_correction_id

        with database.connection() as conn:
            _, maelis_perception = _entity_perception_context(conn, session_id, maelis_id)
            _, brina_perception = _entity_perception_context(conn, session_id, brina_id)
            relay = conn.execute(
                "SELECT sender_entity_id,recipient_entity_id,version_text,parent_transmission_id "
                "FROM session_knowledge_transmissions WHERE id=?",
                (relay_report_id,),
            ).fetchone()
            origin = conn.execute(
                "SELECT sender_entity_id,recipient_entity_id,version_text "
                "FROM session_knowledge_transmissions WHERE id=?",
                (origin_report_id,),
            ).fetchone()

        maelis_report = next(
            report for report in maelis_perception["knowledge_reports"]
            if report["transmission_id"] == relay_report_id
        )
        brina_origin_report = next(
            report for report in brina_perception["knowledge_reports"]
            if report["transmission_id"] == origin_report_id
        )
        chain = maelis_report["provenance_chain"]
        assert maelis_report["provenance_complete"] is True
        assert [item["sender_entity_id"] for item in chain] == [protagonist_id, brina_id]
        assert [item["recipient_entity_id"] for item in chain] == [brina_id, maelis_id]
        assert [item["version_text"] for item in chain] == [original_text, relay_text]
        assert maelis_report["originator_entity_id"] == protagonist_id
        assert maelis_report["originator_name"] == "Protagonista"
        assert maelis_report["relay_count"] == 1
        assert maelis_report["report_status"] == "corrected"
        assert maelis_report["current_reported_version"] == final_text
        assert [item["replacement_text"] for item in maelis_report["correction_history"]] == [
            corrected_text, final_text
        ]
        assert [item["version_number"] for item in maelis_report["correction_history"]] == [1, 2]
        assert maelis_report["correction_history"][-1]["correction_event_id"] == second_event["id"]
        assert brina_origin_report["report_status"] == "active"
        assert brina_origin_report["current_reported_version"] == original_text
        assert relay["version_text"] == relay_text
        assert relay["parent_transmission_id"] == origin_report_id
        assert origin["version_text"] == original_text


def test_rumor_correction_requires_rumor_event_and_cannot_be_misattributed():
    with TestClient(app) as client:
        seeded = client.post("/api/demo/seed", json={}).json()
        world_id, session_id = seeded["world_id"], seeded["session_id"]
        ids = _entity_ids_by_name(client, world_id)
        protagonist_id = next(
            value for name, value in ids.items()
            if name.lower() in {"protagonista", "protagonist"}
        )
        brina_id = ids["Brina Solcor"]
        maelis_id = ids["Maelis Orven"]
        source_event_id = _record_source_event(
            session_id, protagonist_id, "rumor-correction-kind-source"
        )
        origin_report_id = _approve_knowledge_testimony(
            client, session_id, source_event_id, protagonist_id, brina_id,
            "rumor-correction-kind-origin", "El sendero estaba bloqueado.",
        )
        relay_report_id = _approve_knowledge_rumor(
            client, session_id, source_event_id, origin_report_id,
            brina_id, maelis_id, "rumor-correction-kind-relay",
            "Brina dice que el sendero estaba bloqueado.",
        )

        wrong_kind = NarratorResponse(
            narration="Brina intenta corregir una retransmisión con el tipo de evento equivocado.",
            elapsed_minutes=0,
            events=[EventProposal(
                ref="rumor-correction-wrong-kind",
                kind="knowledge",
                entity_id=brina_id,
                description="Brina intenta corregir un rumor con un evento knowledge.",
                witness_ids=[brina_id, maelis_id],
            )],
            knowledge_corrections=[KnowledgeCorrectionProposal(
                event_ref="rumor-correction-wrong-kind",
                original_transmission_id=relay_report_id,
                sender_entity_id=brina_id,
                recipient_entity_id=maelis_id,
                correction_kind="corrected",
                replacement_text="Una versión corregida.",
                rationale="La propuesta usa el tipo de evento equivocado.",
            )],
        )
        _, _, notes = _apply_synthetic_result(
            session_id, "Intento corregir el rumor.", wrong_kind
        )
        assert any("requiere un evento rumor" in note for note in notes)

        forged = NarratorResponse(
            narration="Maelis intenta corregir el rumor que Brina retransmitió.",
            elapsed_minutes=0,
            events=[EventProposal(
                ref="rumor-correction-forged",
                kind="rumor",
                entity_id=maelis_id,
                description="Maelis suplanta a Brina al corregir su retransmisión.",
                witness_ids=[maelis_id, protagonist_id],
            )],
            knowledge_corrections=[KnowledgeCorrectionProposal(
                event_ref="rumor-correction-forged",
                original_transmission_id=relay_report_id,
                sender_entity_id=maelis_id,
                recipient_entity_id=protagonist_id,
                correction_kind="retracted",
                replacement_text="",
                rationale="Maelis intenta retirar una versión que no emitió.",
            )],
        )
        _, _, forged_notes = _apply_synthetic_result(
            session_id, "Intento retirar el informe ajeno.", forged
        )
        assert any("solo el emisor original" in note for note in forged_notes)



def test_incomplete_rumor_provenance_does_not_guess_the_originator():
    with TestClient(app) as client:
        seeded = client.post("/api/demo/seed", json={}).json()
        world_id, session_id = seeded["world_id"], seeded["session_id"]
        ids = _entity_ids_by_name(client, world_id)
        protagonist_id = next(
            value for name, value in ids.items()
            if name.lower() in {"protagonista", "protagonist"}
        )
        brina_id = ids["Brina Solcor"]
        maelis_id = ids["Maelis Orven"]
        source_event_id = _record_source_event(
            session_id, protagonist_id, "incomplete-rumor-provenance-source"
        )
        origin_report_id = _approve_knowledge_testimony(
            client, session_id, source_event_id, protagonist_id, brina_id,
            "incomplete-rumor-provenance-origin", "Vi una señal junto al sendero.",
        )
        relay_report_id = _approve_knowledge_rumor(
            client, session_id, source_event_id, origin_report_id,
            brina_id, maelis_id, "incomplete-rumor-provenance-relay",
            "Brina dice que vio una señal junto al sendero.",
        )
        with database.transaction() as conn:
            conn.execute(
                "UPDATE session_knowledge_transmissions SET parent_transmission_id=? WHERE id=?",
                ("missing-parent-transmission", relay_report_id),
            )
            _, perception = _entity_perception_context(conn, session_id, maelis_id)
        report = next(
            item for item in perception["knowledge_reports"]
            if item["transmission_id"] == relay_report_id
        )
        assert report["provenance_complete"] is False
        assert report["provenance_chain"] == []
        assert report["origin_transmission_id"] == ""
        assert report["originator_entity_id"] == ""
        assert report["originator_name"] == ""


def test_npc_report_supports_append_only_sequential_correction_versions():
    with TestClient(app) as client:
        seeded = client.post("/api/demo/seed", json={}).json()
        world_id, session_id = seeded["world_id"], seeded["session_id"]
        ids = _entity_ids_by_name(client, world_id)
        protagonist_id = next(
            value for name, value in ids.items()
            if name.lower() in {"protagonista", "protagonist"}
        )
        brina_id = ids["Brina Solcor"]
        source_event_id = _record_source_event(
            session_id, protagonist_id, "correction-chain-source"
        )
        original_text = "Vi una señal en la roca."
        report_id = _approve_knowledge_testimony(
            client, session_id, source_event_id, protagonist_id, brina_id,
            "correction-chain-original", original_text,
        )

        _, first_id, first_approval = _approve_knowledge_correction(
            client, session_id, report_id, protagonist_id, brina_id,
            "correction-chain-first", "corrected",
            "Recordé mal la ubicación exacta.",
            "La señal estaba en el tronco cercano.",
        )
        assert first_approval["knowledge_corrections"][0]["parent_correction_id"] == ""

        second_text = "La señal estaba en la cara norte del tronco."
        _, second_id, second_approval = _approve_knowledge_correction(
            client, session_id, report_id, protagonist_id, brina_id,
            "correction-chain-second", "corrected",
            "Al revisar el lugar, precisé qué cara del tronco tenía la señal.",
            second_text,
            parent_correction_id=first_id,
        )
        assert second_approval["knowledge_corrections"][0]["parent_correction_id"] == first_id

        with database.connection() as conn:
            rows = conn.execute(
                "SELECT id,parent_correction_id,correction_kind,replacement_text "
                "FROM session_knowledge_corrections "
                "WHERE session_id=? AND original_transmission_id=?",
                (session_id, report_id),
            ).fetchall()
            _, perception = _entity_perception_context(conn, session_id, brina_id)
            original = conn.execute(
                "SELECT version_text FROM session_knowledge_transmissions WHERE id=?",
                (report_id,),
            ).fetchone()
        assert len(rows) == 2
        row_by_id = {row["id"]: row for row in rows}
        assert row_by_id[first_id]["parent_correction_id"] is None
        assert row_by_id[second_id]["parent_correction_id"] == first_id
        assert row_by_id[first_id]["replacement_text"] == "La señal estaba en el tronco cercano."

        received = next(
            item for item in perception["knowledge_reports"]
            if item["transmission_id"] == report_id
        )
        history = received["correction_history"]
        assert [item["correction_id"] for item in history] == [first_id, second_id]
        assert [item["version_number"] for item in history] == [1, 2]
        assert received["report_status"] == "corrected"
        assert received["correction"]["correction_id"] == second_id
        assert received["current_reported_version"] == second_text
        assert received["reported_version"] == original_text
        assert received["epistemic_status"] == "reported_not_verified"
        assert original["version_text"] == original_text

        # Undo/restore must preserve the chain even if snapshot row order does
        # not happen to put the parent before its child.
        with database.transaction() as conn:
            snapshot = main_module.capture_turn_state(conn, session_id)
            main_module.restore_turn_state(conn, session_id, snapshot)
            restored_chain = conn.execute(
                "SELECT id,parent_correction_id FROM session_knowledge_corrections "
                "WHERE session_id=? AND original_transmission_id=?",
                (session_id, report_id),
            ).fetchall()
        restored_by_id = {row["id"]: row for row in restored_chain}
        assert len(restored_chain) == 2
        assert restored_by_id[first_id]["parent_correction_id"] is None
        assert restored_by_id[second_id]["parent_correction_id"] == first_id

        # A stale proposal cannot branch from the first correction once the
        # second version is already the current leaf.
        stale = NarratorResponse(
            narration="El emisor intenta volver a corregir desde una versión antigua.",
            elapsed_minutes=0,
            events=[EventProposal(
                ref="correction-chain-stale-parent",
                kind="knowledge",
                entity_id=protagonist_id,
                description="El protagonista presenta una rectificación basada en una versión antigua.",
                witness_ids=[protagonist_id, brina_id],
            )],
            knowledge_corrections=[KnowledgeCorrectionProposal(
                event_ref="correction-chain-stale-parent",
                original_transmission_id=report_id,
                parent_correction_id=first_id,
                sender_entity_id=protagonist_id,
                recipient_entity_id=brina_id,
                correction_kind="corrected",
                replacement_text="Una tercera versión que parte de un padre obsoleto.",
                rationale="La propuesta no debe crear una rama.",
            )],
        )
        _, _, notes = _apply_synthetic_result(
            session_id, "Intento corregir desde una versión antigua.", stale
        )
        assert any("no coincide con la versión vigente" in note for note in notes)
        with database.connection() as conn:
            count = conn.execute(
                "SELECT COUNT(*) AS n FROM session_knowledge_corrections "
                "WHERE session_id=? AND original_transmission_id=?",
                (session_id, report_id),
            ).fetchone()["n"]
        assert count == 2


def test_same_communication_cannot_both_transmit_and_correct_a_report():
    with TestClient(app) as client:
        seeded = client.post("/api/demo/seed", json={}).json()
        world_id, session_id = seeded["world_id"], seeded["session_id"]
        ids = _entity_ids_by_name(client, world_id)
        protagonist_id = next(
            value for name, value in ids.items()
            if name.lower() in {"protagonista", "protagonist"}
        )
        brina_id = ids["Brina Solcor"]
        source_event_id = _record_source_event(
            session_id, protagonist_id, "mixed-communication-source"
        )
        original_id = _approve_knowledge_testimony(
            client, session_id, source_event_id, protagonist_id, brina_id,
            "mixed-communication-original", "Vi una señal junto al sendero.",
        )

        proposal = NarratorResponse(
            narration="El protagonista intenta repetir y corregir al mismo tiempo su comunicación.",
            elapsed_minutes=0,
            events=[EventProposal(
                ref="mixed-transmission-correction",
                kind="knowledge",
                entity_id=protagonist_id,
                description="Acto ambiguo que mezcla un testimonio nuevo y la rectificación de otro.",
                witness_ids=[protagonist_id, brina_id],
            )],
            knowledge_transmissions=[KnowledgeTransmissionProposal(
                event_ref="mixed-transmission-correction",
                source_event_id=source_event_id,
                sender_entity_id=protagonist_id,
                recipient_entity_id=brina_id,
                transmission_kind="testimony",
                version_text="Una versión repetida mientras se intenta corregir la anterior.",
            )],
            knowledge_corrections=[KnowledgeCorrectionProposal(
                event_ref="mixed-transmission-correction",
                original_transmission_id=original_id,
                sender_entity_id=protagonist_id,
                recipient_entity_id=brina_id,
                correction_kind="retracted",
                replacement_text="",
                rationale="El protagonista intenta retirar la afirmación anterior.",
            )],
        )
        turn_id, _, pending_notes = _apply_synthetic_result(
            session_id, "Repito y retiro la información anterior.", proposal
        )
        with database.connection() as conn:
            event = conn.execute(
                "SELECT id,status FROM events WHERE session_id=? AND turn_id=?",
                (session_id, turn_id),
            ).fetchone()
            correction_count = conn.execute(
                "SELECT COUNT(*) AS n FROM session_knowledge_corrections "
                "WHERE session_id=?",
                (session_id,),
            ).fetchone()["n"]
            transmission_count = conn.execute(
                "SELECT COUNT(*) AS n FROM session_knowledge_transmissions "
                "WHERE session_id=?",
                (session_id,),
            ).fetchone()["n"]
        assert event is not None and event["status"] == "pending"
        assert correction_count == 0
        assert transmission_count == 1
        assert any("no se puede mezclar" in note for note in pending_notes)
        state = client.get(f"/api/sessions/{session_id}/state").json()
        mixed_event = next(
            item for item in state["pending_events"] if item["id"] == event["id"]
        )
        assert mixed_event["knowledge_transmission_proposals"] == []
        assert mixed_event["knowledge_correction_proposals"] == []


def test_npc_retraction_withdraws_only_the_sender_statement_and_rejects_impersonation():
    with TestClient(app) as client:
        seeded = client.post("/api/demo/seed", json={}).json()
        world_id, session_id = seeded["world_id"], seeded["session_id"]
        ids = _entity_ids_by_name(client, world_id)
        protagonist_id = next(
            value for name, value in ids.items()
            if name.lower() in {"protagonista", "protagonist"}
        )
        brina_id = ids["Brina Solcor"]
        maelis_id = ids["Maelis Orven"]
        source_event_id = _record_source_event(
            session_id, protagonist_id, "retraction-source-event"
        )
        original_text = "Vi una figura moverse detrás de los árboles."
        report_id = _approve_knowledge_testimony(
            client, session_id, source_event_id, protagonist_id, brina_id,
            "retraction-original-report", original_text,
        )

        _, correction_id, approval = _approve_knowledge_correction(
            client, session_id, report_id, protagonist_id, brina_id,
            "retraction-event-approved", "retracted",
            "No estoy seguro de haber visto una figura; retiro mi afirmación.",
        )
        assert approval["knowledge_corrections"][0]["correction_kind"] == "retracted"
        with database.connection() as conn:
            brina_conditions, brina_perception = _entity_perception_context(conn, session_id, brina_id)
            original = conn.execute(
                "SELECT version_text FROM session_knowledge_transmissions WHERE id=?",
                (report_id,),
            ).fetchone()
            correction = conn.execute(
                "SELECT correction_kind,replacement_text,sender_entity_id,recipient_entity_id "
                "FROM session_knowledge_corrections WHERE id=?",
                (correction_id,),
            ).fetchone()
        withdrawn = next(
            item for item in brina_perception["knowledge_reports"]
            if item["transmission_id"] == report_id
        )
        assert original["version_text"] == original_text
        assert correction["correction_kind"] == "retracted"
        assert correction["replacement_text"] == ""
        assert correction["sender_entity_id"] == protagonist_id
        assert correction["recipient_entity_id"] == brina_id
        assert withdrawn["report_status"] == "retracted"
        assert withdrawn["current_reported_version"] == ""
        assert withdrawn["reported_version"] == original_text
        assert brina_conditions.get("received_report_retracted:" + report_id) is True

        forged = NarratorResponse(
            narration="Maelis tenta corregir una afirmación ajena.",
            elapsed_minutes=0,
            events=[EventProposal(
                ref="forged-correction-event",
                kind="knowledge",
                entity_id=maelis_id,
                description="Maelis afirma corregir un testimonio que no emitió.",
                witness_ids=[maelis_id, brina_id],
            )],
            knowledge_corrections=[KnowledgeCorrectionProposal(
                event_ref="forged-correction-event",
                original_transmission_id=report_id,
                sender_entity_id=maelis_id,
                recipient_entity_id=brina_id,
                correction_kind="retracted",
                replacement_text="",
                rationale="Maelis intenta retirar una versión de otra persona.",
            )],
        )
        _, _, pending_notes = _apply_synthetic_result(
            session_id, "Maelis intenta retirar el informe.", forged
        )
        assert any("solo el emisor original" in note for note in pending_notes)
        with database.connection() as conn:
            count = conn.execute(
                "SELECT COUNT(*) AS n FROM session_knowledge_corrections "
                "WHERE session_id=? AND original_transmission_id=?",
                (session_id, report_id),
            ).fetchone()["n"]
        assert count == 1


def test_new_report_assessment_replans_agendas_without_advancing_clock_or_replaying(monkeypatch):
    planned_calls = []

    def record_planning_call(conn, session_id, current_total_minutes):
        planned_calls.append((session_id, current_total_minutes))
        return 2

    with TestClient(app) as client:
        seeded = client.post("/api/demo/seed", json={}).json()
        world_id, session_id = seeded["world_id"], seeded["session_id"]
        ids = _entity_ids_by_name(client, world_id)
        protagonist_id = next(
            value for name, value in ids.items()
            if name.lower() in {"protagonista", "protagonist"}
        )
        brina_id = ids["Brina Solcor"]
        maelis_id = ids["Maelis Orven"]

        source = NarratorResponse(
            narration="El protagonista y Maelis observan la misma marca.",
            events=[EventProposal(
                ref="assessment-replan-source",
                kind="clue",
                entity_id=protagonist_id,
                description="Una marca reciente aparece en el tronco.",
                witness_ids=[protagonist_id, maelis_id],
                continuity=True,
                importance=4,
            )],
        )
        source_turn, _, _ = _apply_synthetic_result(
            session_id, "Observo la marca junto a Maelis.", source
        )
        with database.connection() as conn:
            source_event = conn.execute(
                "SELECT id,status FROM events WHERE session_id=? AND turn_id=?",
                (session_id, source_turn),
            ).fetchone()
        assert source_event is not None and source_event["status"] == "recorded"
        first_report_id = _approve_knowledge_testimony(
            client, session_id, source_event["id"], protagonist_id, brina_id,
            "assessment-replan-first-report",
            "Vi una marca reciente en el tronco.",
        )
        second_report_id = _approve_knowledge_testimony(
            client, session_id, source_event["id"], maelis_id, brina_id,
            "assessment-replan-second-report",
            "La marca parece antigua y cubierta de musgo.",
        )

        # Preparing the source and approving the two reports can also replan.
        # Start observing only when the new assessment is about to be submitted.
        monkeypatch.setattr(
            main_module, "plan_autonomous_behavior_agendas", record_planning_call
        )

        with database.connection() as conn:
            current = conn.execute(
                "SELECT day,minute_of_day FROM sessions WHERE id=?",
                (session_id,),
            ).fetchone()
        current_total = (int(current["day"]) - 1) * 1440 + int(current["minute_of_day"])

        payload = {
            "request_id": "brina-assessment-replans-agenda-001",
            "assessor_entity_id": brina_id,
            "stance": "uncertain",
            "confidence": 42,
            "evidence_report_id": second_report_id,
            "evidence_event_id": "",
            "rationale": "Los dos informes describen de forma distinta la antigüedad de la marca.",
        }
        response = client.post(
            f"/api/sessions/{session_id}/knowledge-reports/{first_report_id}/assessments",
            json=payload,
        )
        assert response.status_code == 200, response.text
        assert response.json()["replayed"] is False
        assert response.json()["planned_activities"] == 2
        assert planned_calls == [(session_id, current_total)]

        with database.connection() as conn:
            clock_after = conn.execute(
                "SELECT day,minute_of_day FROM sessions WHERE id=?",
                (session_id,),
            ).fetchone()
        assert (clock_after["day"], clock_after["minute_of_day"]) == (
            current["day"], current["minute_of_day"]
        )

        replay = client.post(
            f"/api/sessions/{session_id}/knowledge-reports/{first_report_id}/assessments",
            json=payload,
        )
        assert replay.status_code == 200, replay.text
        assert replay.json()["replayed"] is True
        # A duplicate request must not run the planner or append another opinion.
        assert planned_calls == [(session_id, current_total)]



def _record_shared_witness_source(session_id, protagonist_id, witness_ids, event_ref):
    result = NarratorResponse(
        narration="Varios personajes presencian el mismo acontecimiento.",
        elapsed_minutes=0,
        events=[EventProposal(
            ref=event_ref,
            kind="clue",
            entity_id=protagonist_id,
            description="El estado del puente queda observado por los testigos presentes.",
            witness_ids=witness_ids,
            continuity=True,
            importance=4,
        )],
    )
    turn_id, _, _ = _apply_synthetic_result(
        session_id, "Observo el puente junto a los demás.", result
    )
    with database.connection() as conn:
        event = conn.execute(
            "SELECT id,status FROM events WHERE session_id=? AND turn_id=?",
            (session_id, turn_id),
        ).fetchone()
    assert event is not None and event["status"] == "recorded"
    return str(event["id"])


def _save_semantic_reasoning(
    client, session_id, assessor_id, left_id, right_id, left_correction_id="",
    right_correction_id="", outcome="uncertain", request_id="semantic-reasoning-0001",
):
    return client.post(
        f"/api/sessions/{session_id}/knowledge-comparisons/{left_id}/{right_id}/reasoning",
        json={
            "request_id": request_id,
            "assessor_entity_id": assessor_id,
            "left_correction_id": left_correction_id,
            "right_correction_id": right_correction_id,
            "outcome": outcome,
            "confidence": 63,
            "rationale": "Comparé únicamente las versiones que recibí y la procedencia disponible.",
        },
    )


def test_protagonist_cannot_record_private_npc_reasoning():
    with TestClient(app) as client:
        seeded = client.post("/api/demo/seed", json={}).json()
        world_id, session_id = seeded["world_id"], seeded["session_id"]
        ids = _entity_ids_by_name(client, world_id)
        protagonist_id = next(
            value for name, value in ids.items()
            if name.lower() in {"protagonista", "protagonist"}
        )
        brina_id = ids["Brina Solcor"]
        maelis_id = ids["Maelis Orven"]
        source_event_id = _record_shared_witness_source(
            session_id, protagonist_id,
            [protagonist_id, brina_id, maelis_id],
            "protagonist-must-not-assess-source",
        )
        left_id = _approve_knowledge_testimony(
            client, session_id, source_event_id, brina_id, protagonist_id,
            "protagonist-assessment-left",
            "El puente estaba intacto por la mañana.",
        )
        right_id = _approve_knowledge_testimony(
            client, session_id, source_event_id, maelis_id, protagonist_id,
            "protagonist-assessment-right",
            "El puente estaba destruido por la mañana.",
        )

        response = _save_semantic_reasoning(
            client, session_id, protagonist_id, left_id, right_id,
            outcome="uncertain",
            request_id="protagonist-private-reasoning-rejected-001",
        )
        assert response.status_code == 422, response.text
        assert "reservadas a PNJ" in response.json()["detail"]
        with database.connection() as conn:
            saved = conn.execute(
                "SELECT COUNT(*) AS n FROM session_knowledge_reasoning_assessments "
                "WHERE session_id=? AND assessor_entity_id=?",
                (session_id, protagonist_id),
            ).fetchone()["n"]
        assert saved == 0


def test_reasoning_history_context_keeps_the_latest_300_records():
    with TestClient(app) as client:
        seeded = client.post("/api/demo/seed", json={}).json()
        world_id, session_id = seeded["world_id"], seeded["session_id"]
        ids = _entity_ids_by_name(client, world_id)
        protagonist_id = next(
            value for name, value in ids.items()
            if name.lower() in {"protagonista", "protagonist"}
        )
        brina_id = ids["Brina Solcor"]
        maelis_id = ids["Maelis Orven"]
        source_event_id = _record_shared_witness_source(
            session_id, protagonist_id, [protagonist_id, brina_id, maelis_id],
            "reasoning-history-retention-source",
        )
        left_id = _approve_knowledge_testimony(
            client, session_id, source_event_id, protagonist_id, brina_id,
            "reasoning-history-retention-left",
            "El puente estaba intacto por la mañana.",
        )
        right_id = _approve_knowledge_testimony(
            client, session_id, source_event_id, maelis_id, brina_id,
            "reasoning-history-retention-right",
            "El puente estaba destruido por la mañana.",
        )

        with database.connection() as conn:
            session = conn.execute(
                "SELECT day,minute_of_day FROM sessions WHERE id=?",
                (session_id,),
            ).fetchone()
            current_total = (int(session["day"]) - 1) * 1440 + int(session["minute_of_day"])
            for index in range(305):
                conn.execute(
                    "INSERT INTO session_knowledge_reasoning_assessments("
                    "id,session_id,request_id,assessor_entity_id,left_transmission_id,left_correction_id,"
                    "right_transmission_id,right_correction_id,left_source_root_id,right_source_root_id,"
                    "source_independence,outcome,confidence,rationale,assessed_total_minutes,created_at"
                    ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        f"reasoning-history-retention-{index}",
                        session_id,
                        f"reasoning-history-request-{index}",
                        brina_id,
                        left_id,
                        "",
                        right_id,
                        "",
                        "root-left",
                        "root-right",
                        "independent",
                        "uncertain",
                        50,
                        "Registro sintético para comprobar retención del historial.",
                        current_total + index,
                        f"2026-11-13 00:{index // 60:02d}:{index % 60:02d}",
                    ),
                )
            # Push the two reports referenced by these old opinions outside the
            # compact latest-20 report list. The historical audit must still
            # reconstruct their exact original wording from persistent records.
            for index in range(21):
                communication_event_id = f"history-retention-communication-{index:03d}"
                conn.execute(
                    "INSERT INTO events("
                    "id,session_id,turn_id,external_ref,kind,entity_id,description,"
                    "witnesses_json,continuity,importance,status"
                    ") VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        communication_event_id,
                        session_id,
                        f"history-retention-turn-{index:03d}",
                        "communication",
                        "knowledge",
                        maelis_id,
                        "Maelis entrega un informe reciente a Brina.",
                        f'["{maelis_id}","{brina_id}"]',
                        0,
                        1,
                        "recorded",
                    ),
                )
                conn.execute(
                    "INSERT INTO session_knowledge_transmissions("
                    "id,session_id,request_id,source_event_id,communication_event_id,"
                    "sender_entity_id,recipient_entity_id,transmission_kind,version_text,"
                    "location,transmitted_total_minutes,parent_transmission_id,parent_correction_id,created_at"
                    ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        f"history-retention-report-{index:03d}",
                        session_id,
                        f"history-retention-request-{index:03d}",
                        source_event_id,
                        communication_event_id,
                        maelis_id,
                        brina_id,
                        "testimony",
                        f"Informe reciente número {index}.",
                        "Bosque de los Siete Ecos",
                        current_total,
                        "",
                        "",
                        f"9999-01-01 00:{index // 60:02d}:{index % 60:02d}",
                    ),
                )
            _, perception = _entity_perception_context(conn, session_id, brina_id)

        assert len(perception["knowledge_reports"]) == 20
        assert all(
            item["transmission_id"] not in {left_id, right_id}
            for item in perception["knowledge_reports"]
        )
        history = perception["knowledge_reasoning_history"]
        assert len(history) == 100
        assert history[0]["request_id"] == "reasoning-history-request-205"
        assert history[-1]["request_id"] == "reasoning-history-request-304"
        assert history[0]["left_version_text"] == "El puente estaba intacto por la mañana."
        assert history[0]["right_version_text"] == "El puente estaba destruido por la mañana."
        assert history[0]["left_report_status"] == "active"
        assert history[0]["right_report_status"] == "active"


def test_semantic_reasoning_is_personal_idempotent_snapshot_safe_and_clock_neutral(monkeypatch):
    planner_calls = []

    def record_planner_call(conn, session_id, current_total_minutes):
        planner_calls.append((session_id, current_total_minutes))
        return 1

    monkeypatch.setattr(
        main_module, "plan_autonomous_behavior_agendas", record_planner_call
    )

    with TestClient(app) as client:
        seeded = client.post("/api/demo/seed", json={}).json()
        world_id, session_id = seeded["world_id"], seeded["session_id"]
        ids = _entity_ids_by_name(client, world_id)
        protagonist_id = next(
            value for name, value in ids.items()
            if name.lower() in {"protagonista", "protagonist"}
        )
        brina_id = ids["Brina Solcor"]
        maelis_id = ids["Maelis Orven"]
        sera_id = ids["Sera Linde"]

        source_event_id = _record_shared_witness_source(
            session_id, protagonist_id, [protagonist_id, maelis_id],
            "semantic-reasoning-source",
        )
        left_id = _approve_knowledge_testimony(
            client, session_id, source_event_id, protagonist_id, brina_id,
            "semantic-reasoning-left", "El puente estaba destruido por la mañana.",
        )
        right_id = _approve_knowledge_testimony(
            client, session_id, source_event_id, maelis_id, brina_id,
            "semantic-reasoning-right", "El puente estaba intacto por la mañana.",
        )

        with database.connection() as conn:
            _, brina_perception = _entity_perception_context(conn, session_id, brina_id)
            _, maelis_perception = _entity_perception_context(conn, session_id, maelis_id)
            before_session = conn.execute(
                "SELECT day,minute_of_day,current_location FROM sessions WHERE id=?",
                (session_id,),
            ).fetchone()
            before_presence = conn.execute(
                "SELECT location,presence_status FROM session_presence "
                "WHERE session_id=? AND entity_id=?",
                (session_id, protagonist_id),
            ).fetchone()
            before_inventory = [
                tuple(row) for row in conn.execute(
                    "SELECT item_key,quantity,condition,carrier_entity_id,location "
                    "FROM inventory_items WHERE session_id=? ORDER BY item_key",
                    (session_id,),
                ).fetchall()
            ]

        comparison = next(
            item for item in brina_perception["knowledge_comparisons"]
            if {item["left_report_id"], item["right_report_id"]} == {left_id, right_id}
        )
        assert comparison["semantic_analysis"]["relation"] == "possible_conflict"
        assert comparison["semantic_analysis"]["source_independence"] == "independent"
        assert comparison["semantic_analysis"]["independent_corroboration_count"] == 2
        assert comparison["left_correction_id"] == ""
        assert comparison["right_correction_id"] == ""
        assert maelis_perception["knowledge_reports"] == []
        assert maelis_perception["knowledge_comparisons"] == []

        left_report_id = comparison["left_report_id"]
        right_report_id = comparison["right_report_id"]
        # Test only planner calls caused by the new reasoning request; approvals
        # while creating the two reports legitimately planned their own agendas.
        planner_calls.clear()
        payload = {
            "request_id": "brina-semantic-reasoning-request-001",
            "assessor_entity_id": brina_id,
            "left_correction_id": comparison["left_correction_id"],
            "right_correction_id": comparison["right_correction_id"],
            "outcome": "contradiction",
            "confidence": 63,
            "rationale": "Dos testimonios recibidos por mí se refieren al mismo puente y periodo con estados incompatibles.",
        }
        response = client.post(
            f"/api/sessions/{session_id}/knowledge-comparisons/"
            f"{left_report_id}/{right_report_id}/reasoning",
            json=payload,
        )
        assert response.status_code == 200, response.text
        assert response.json()["semantic_analysis"]["relation"] == "possible_conflict"
        assert response.json()["reasoning"]["assessor_entity_id"] == brina_id
        assert response.json()["planned_activities"] == 1
        assert len(planner_calls) == 1

        replay = client.post(
            f"/api/sessions/{session_id}/knowledge-comparisons/"
            f"{left_report_id}/{right_report_id}/reasoning",
            json=payload,
        )
        assert replay.status_code == 200, replay.text
        assert replay.json()["replayed"] is True
        assert len(planner_calls) == 1

        # Another NPC cannot use reports that were only delivered to Brina.
        unseen = _save_semantic_reasoning(
            client, session_id, maelis_id, left_report_id, right_report_id,
            outcome="uncertain", request_id="maelis-cannot-use-brina-evidence-001",
        )
        assert unseen.status_code == 404

        with database.connection() as conn:
            after_session = conn.execute(
                "SELECT day,minute_of_day,current_location FROM sessions WHERE id=?",
                (session_id,),
            ).fetchone()
            after_presence = conn.execute(
                "SELECT location,presence_status FROM session_presence "
                "WHERE session_id=? AND entity_id=?",
                (session_id, protagonist_id),
            ).fetchone()
            after_inventory = [
                tuple(row) for row in conn.execute(
                    "SELECT item_key,quantity,condition,carrier_entity_id,location "
                    "FROM inventory_items WHERE session_id=? ORDER BY item_key",
                    (session_id,),
                ).fetchall()
            ]
            assert tuple(after_session) == tuple(before_session)
            assert tuple(after_presence) == tuple(before_presence)
            assert after_inventory == before_inventory

            snapshot = main_module.capture_turn_state(conn, session_id)
            assert len(snapshot["knowledge_reasoning_assessments"]) == 1
            conn.execute(
                "DELETE FROM session_knowledge_reasoning_assessments WHERE session_id=?",
                (session_id,),
            )
            main_module.restore_turn_state(conn, session_id, snapshot)
            restored = conn.execute(
                "SELECT * FROM session_knowledge_reasoning_assessments WHERE session_id=?",
                (session_id,),
            ).fetchall()
            assert len(restored) == 1
            assert restored[0]["left_transmission_id"] == left_report_id
            assert restored[0]["right_transmission_id"] == right_report_id
            assert restored[0]["left_correction_id"] == ""
            assert restored[0]["right_correction_id"] == ""

        # A subsequent approved correction cannot rewrite this opinion; it
        # makes the prior exact-version conclusion historical instead.
        corrected_text = "El puente estaba íntegro por la mañana."
        _, correction_id, _ = _approve_knowledge_correction(
            client, session_id, left_id, protagonist_id, brina_id,
            "semantic-reasoning-left-correction", "corrected",
            "Al revisar lo observado, precisé el estado del puente.",
            corrected_text,
        )
        with database.connection() as conn:
            _, corrected_perception = _entity_perception_context(
                conn, session_id, brina_id
            )
        updated = next(
            item for item in corrected_perception["knowledge_comparisons"]
            if {item["left_report_id"], item["right_report_id"]} == {left_id, right_id}
        )
        assert updated["reasoning_is_current"] is False
        assert len(updated["reasoning_history"]) == 1
        assert updated["reasoning_history"][0]["outcome"] == "contradiction"
        assert updated["reasoning_history"][0]["left_correction_id"] == ""

        # New evidence changes the exact version to an equivalent state.
        # Brina can revise her private view instead of inheriting the old one.
        revised_opinion = _save_semantic_reasoning(
            client, session_id, brina_id,
            updated["left_report_id"], updated["right_report_id"],
            updated["left_correction_id"], updated["right_correction_id"],
            "compatible", "brina-revises-after-new-evidence-001",
        )
        assert revised_opinion.status_code == 200, revised_opinion.text
        with database.connection() as conn:
            _, reassessed_perception = _entity_perception_context(
                conn, session_id, brina_id
            )
        reassessed_pair = next(
            item for item in reassessed_perception["knowledge_comparisons"]
            if {item["left_report_id"], item["right_report_id"]} == {left_id, right_id}
        )
        assert reassessed_pair["reasoning"]["outcome"] == "compatible"
        assert [item["outcome"] for item in reassessed_pair["reasoning_history"]] == [
            "contradiction", "compatible"
        ]
        revised_history = reassessed_pair["reasoning_history"][-1]
        revised_side = (
            "left" if revised_history["left_transmission_id"] == left_id else "right"
        )
        assert revised_history[f"{revised_side}_correction_id"] == correction_id

        # Retraction removes the assertion from current comparisons, but never
        # erases the character's historical opinion or its exact old version.
        _approve_knowledge_correction(
            client, session_id, left_id, protagonist_id, brina_id,
            "semantic-reasoning-left-retraction", "retracted",
            "Retiro la comunicación original tras descubrir que no podía respaldarla.",
            "", correction_id,
        )
        with database.connection() as conn:
            _, retracted_perception = _entity_perception_context(
                conn, session_id, brina_id
            )
        assert not any(
            {item["left_report_id"], item["right_report_id"]} == {left_id, right_id}
            for item in retracted_perception["knowledge_comparisons"]
        )
        historical_rows = [
            item for item in retracted_perception["knowledge_reasoning_history"]
            if {item["left_transmission_id"], item["right_transmission_id"]}
            == {left_report_id, right_report_id}
        ]
        assert len(historical_rows) == 2
        historical_by_outcome = {item["outcome"]: item for item in historical_rows}
        original_opinion = historical_by_outcome["contradiction"]
        revised_opinion = historical_by_outcome["compatible"]
        for historical in historical_rows:
            withdrawn_side = (
                "left" if historical["left_transmission_id"] == left_id else "right"
            )
            assert historical["is_current"] is False
            assert historical[f"{withdrawn_side}_report_status"] == "retracted"
        original_side = (
            "left" if original_opinion["left_transmission_id"] == left_id else "right"
        )
        revised_side = (
            "left" if revised_opinion["left_transmission_id"] == left_id else "right"
        )
        assert original_opinion[f"{original_side}_version_text"] == (
            "El puente estaba destruido por la mañana."
        )
        assert revised_opinion[f"{revised_side}_version_text"] == corrected_text

        # The state API must surface each NPC's private historical conclusions
        # after the current comparison has disappeared due to a retraction.
        state = client.get(f"/api/sessions/{session_id}/state")
        assert state.status_code == 200, state.text
        participants_by_id = {
            item["id"]: item for item in state.json()["participants"]
        }
        brina_history = participants_by_id[brina_id]["knowledge_reasoning_history"]
        assert [
            item["outcome"] for item in brina_history
            if {item["left_transmission_id"], item["right_transmission_id"]}
            == {left_report_id, right_report_id}
        ] == ["contradiction", "compatible"]
        assert any(
            item["left_version_text"] == "El puente estaba destruido por la mañana."
            or item["right_version_text"] == "El puente estaba destruido por la mañana."
            for item in brina_history
        )
        assert participants_by_id[maelis_id]["knowledge_reasoning_history"] == []


def test_two_npcs_can_keep_different_private_conclusions_about_the_same_evidence():
    with TestClient(app) as client:
        seeded = client.post("/api/demo/seed", json={}).json()
        world_id, session_id = seeded["world_id"], seeded["session_id"]
        ids = _entity_ids_by_name(client, world_id)
        protagonist_id = next(
            value for name, value in ids.items()
            if name.lower() in {"protagonista", "protagonist"}
        )
        brina_id = ids["Brina Solcor"]
        maelis_id = ids["Maelis Orven"]
        sera_id = ids["Sera Linde"]
        source_event_id = _record_shared_witness_source(
            session_id, protagonist_id, [protagonist_id, maelis_id],
            "different-npc-opinion-source",
        )
        brina_left = _approve_knowledge_testimony(
            client, session_id, source_event_id, protagonist_id, brina_id,
            "different-opinion-brina-left", "El puente estaba destruido por la mañana.",
        )
        brina_right = _approve_knowledge_testimony(
            client, session_id, source_event_id, maelis_id, brina_id,
            "different-opinion-brina-right", "El puente estaba intacto por la mañana.",
        )
        sera_left = _approve_knowledge_testimony(
            client, session_id, source_event_id, protagonist_id, sera_id,
            "different-opinion-sera-left", "El puente estaba destruido por la mañana.",
        )
        sera_right = _approve_knowledge_testimony(
            client, session_id, source_event_id, maelis_id, sera_id,
            "different-opinion-sera-right", "El puente estaba intacto por la mañana.",
        )

        with database.connection() as conn:
            _, brina_view = _entity_perception_context(conn, session_id, brina_id)
            _, sera_view = _entity_perception_context(conn, session_id, sera_id)
        brina_pair = next(
            item for item in brina_view["knowledge_comparisons"]
            if {item["left_report_id"], item["right_report_id"]} == {brina_left, brina_right}
        )
        sera_pair = next(
            item for item in sera_view["knowledge_comparisons"]
            if {item["left_report_id"], item["right_report_id"]} == {sera_left, sera_right}
        )

        brina_save = _save_semantic_reasoning(
            client, session_id, brina_id, brina_pair["left_report_id"],
            brina_pair["right_report_id"], brina_pair["left_correction_id"],
            brina_pair["right_correction_id"], "contradiction",
            "brina-private-conclusion-001",
        )
        sera_save = _save_semantic_reasoning(
            client, session_id, sera_id, sera_pair["left_report_id"],
            sera_pair["right_report_id"], sera_pair["left_correction_id"],
            sera_pair["right_correction_id"], "compatible",
            "sera-private-conclusion-001",
        )
        assert brina_save.status_code == 200, brina_save.text
        assert sera_save.status_code == 200, sera_save.text

        with database.connection() as conn:
            _, brina_after = _entity_perception_context(conn, session_id, brina_id)
            _, sera_after = _entity_perception_context(conn, session_id, sera_id)
            rows = conn.execute(
                "SELECT assessor_entity_id,outcome FROM session_knowledge_reasoning_assessments "
                "WHERE session_id=? ORDER BY assessor_entity_id",
                (session_id,),
            ).fetchall()
        assert len(rows) == 2
        assert {row["assessor_entity_id"]: row["outcome"] for row in rows} == {
            brina_id: "contradiction",
            sera_id: "compatible",
        }
        assert brina_after["knowledge_comparisons"][0]["reasoning"]["outcome"] == "contradiction"
        assert sera_after["knowledge_comparisons"][0]["reasoning"]["outcome"] == "compatible"
        assert brina_after["knowledge_comparisons"][0]["reasoning"]["assessor_entity_id"] == brina_id
        assert sera_after["knowledge_comparisons"][0]["reasoning"]["assessor_entity_id"] == sera_id



def _approve_npc_rumor(
    client, session_id, source_event_id, sender_id, recipient_id,
    parent_transmission_id, ref, version_text,
):
    result = NarratorResponse(
        narration="Un PNJ retransmite una versión que recibió.",
        elapsed_minutes=0,
        events=[EventProposal(
            ref=ref,
            kind="rumor",
            entity_id=sender_id,
            description=f"{sender_id} retransmite a {recipient_id} una versión recibida.",
            witness_ids=[sender_id, recipient_id],
        )],
        knowledge_transmissions=[KnowledgeTransmissionProposal(
            event_ref=ref,
            source_event_id=source_event_id,
            sender_entity_id=sender_id,
            recipient_entity_id=recipient_id,
            transmission_kind="rumor",
            version_text=version_text,
            parent_transmission_id=parent_transmission_id,
        )],
    )
    turn_id, _, _ = _apply_synthetic_result(
        session_id, "Retransmito lo que escuché.", result
    )
    with database.connection() as conn:
        event = conn.execute(
            "SELECT id,status FROM events WHERE session_id=? AND turn_id=?",
            (session_id, turn_id),
        ).fetchone()
    assert event is not None and event["status"] == "pending"
    approved = client.post(
        f"/api/sessions/{session_id}/events/{event['id']}/approve"
    )
    assert approved.status_code == 200, approved.text
    with database.connection() as conn:
        transmission = conn.execute(
            "SELECT id FROM session_knowledge_transmissions "
            "WHERE session_id=? AND communication_event_id=?",
            (session_id, event["id"]),
        ).fetchone()
    assert transmission is not None
    return str(transmission["id"])


def test_retransmitted_versions_from_one_origin_are_not_independent_evidence():
    with TestClient(app) as client:
        seeded = client.post("/api/demo/seed", json={}).json()
        world_id, session_id = seeded["world_id"], seeded["session_id"]
        ids = _entity_ids_by_name(client, world_id)
        protagonist_id = next(
            value for name, value in ids.items()
            if name.lower() in {"protagonista", "protagonist"}
        )
        brina_id = ids["Brina Solcor"]
        maelis_id = ids["Maelis Orven"]
        sera_id = ids["Sera Linde"]
        source_event_id = _record_shared_witness_source(
            session_id, protagonist_id, [protagonist_id],
            "one-origin-rumor-source",
        )
        root_report_id = _approve_knowledge_testimony(
            client, session_id, source_event_id, protagonist_id, brina_id,
            "one-origin-root-report", "El puente estaba intacto por la mañana.",
        )
        brina_to_sera = _approve_npc_rumor(
            client, session_id, source_event_id, brina_id, sera_id,
            root_report_id, "one-origin-brina-to-sera",
            "El puente estaba intacto por la mañana.",
        )
        brina_to_maelis = _approve_npc_rumor(
            client, session_id, source_event_id, brina_id, maelis_id,
            root_report_id, "one-origin-brina-to-maelis",
            "Brina afirma que el puente estaba intacto por la mañana.",
        )
        maelis_to_sera = _approve_npc_rumor(
            client, session_id, source_event_id, maelis_id, sera_id,
            brina_to_maelis, "one-origin-maelis-to-sera",
            "El puente estaba destruido por la mañana.",
        )
        # Separate root transmission IDs do not make one witness independent
        # of themselves when they describe the same source event.
        protagonist_second_root = _approve_knowledge_testimony(
            client, session_id, source_event_id, protagonist_id, maelis_id,
            "one-origin-second-root", "El puente estaba destruido por la mañana.",
        )
        maelis_second_route = _approve_npc_rumor(
            client, session_id, source_event_id, maelis_id, sera_id,
            protagonist_second_root, "one-origin-maelis-second-route",
            "El puente estaba destruido por la mañana.",
        )

        with database.connection() as conn:
            _, sera_perception = _entity_perception_context(conn, session_id, sera_id)
        pair = next(
            item for item in sera_perception["knowledge_comparisons"]
            if {item["left_report_id"], item["right_report_id"]}
            == {brina_to_sera, maelis_to_sera}
        )
        analysis = pair["semantic_analysis"]
        assert analysis["relation"] == "same_source_possible_conflict"
        assert analysis["source_independence"] == "same_lineage"
        assert analysis["independent_corroboration_count"] == 1
        assert analysis["is_truth_finding"] is False

        payload = {
            "request_id": "sera-legacy-contradiction-one-origin",
            "assessor_entity_id": sera_id,
            "stance": "contradicts",
            "confidence": 70,
            "evidence_report_id": maelis_to_sera,
            "evidence_event_id": "",
            "rationale": "Los rumores retransmitidos parecen incompatibles.",
        }
        legacy = client.post(
            f"/api/sessions/{session_id}/knowledge-reports/"
            f"{brina_to_sera}/assessments",
            json=payload,
        )
        assert legacy.status_code == 422
        assert "fuente independiente" in legacy.json()["detail"]

        refused = _save_semantic_reasoning(
            client, session_id, sera_id, brina_to_sera, maelis_to_sera,
            pair["left_correction_id"], pair["right_correction_id"],
            "contradiction", "sera-cannot-overcount-one-origin-001",
        )
        assert refused.status_code == 422
        assert "procedencia independiente completa" in refused.json()["detail"]

        separate_root_pair = next(
            item for item in sera_perception["knowledge_comparisons"]
            if {item["left_report_id"], item["right_report_id"]}
            == {brina_to_sera, maelis_second_route}
        )
        assert separate_root_pair["semantic_analysis"]["source_independence"] == "same_lineage"
        assert separate_root_pair["semantic_analysis"]["independent_corroboration_count"] == 1



def test_identical_testimonies_get_private_corroboration_summary_without_becoming_contradictions():
    with TestClient(app) as client:
        seeded = client.post("/api/demo/seed", json={}).json()
        world_id, session_id = seeded["world_id"], seeded["session_id"]
        ids = _entity_ids_by_name(client, world_id)
        protagonist_id = next(
            value for name, value in ids.items()
            if name.lower() in {"protagonista", "protagonist"}
        )
        brina_id = ids["Brina Solcor"]
        maelis_id = ids["Maelis Orven"]

        source_event_id = _record_shared_witness_source(
            session_id, protagonist_id,
            [protagonist_id, maelis_id, brina_id],
            "identical-testimony-source",
        )
        first_id = _approve_knowledge_testimony(
            client, session_id, source_event_id, protagonist_id, brina_id,
            "identical-testimony-first", "El puente estaba intacto por la mañana.",
        )
        second_id = _approve_knowledge_testimony(
            client, session_id, source_event_id, maelis_id, brina_id,
            "identical-testimony-second", "  EL PUENTE estaba intacto por la mañana.  ",
        )

        with database.connection() as conn:
            _, brina_perception = _entity_perception_context(conn, session_id, brina_id)
            _, maelis_perception = _entity_perception_context(conn, session_id, maelis_id)
        assert brina_perception["knowledge_comparisons"] == []
        assert len(brina_perception["knowledge_corroborations"]) == 1
        group = brina_perception["knowledge_corroborations"][0]
        assert set(item["transmission_id"] for item in group["reports"]) == {first_id, second_id}
        assert group["text_match"] == "normalized_exact"
        assert group["source_event_id"] == source_event_id
        assert group["distinct_sender_count"] == 2
        assert group["independent_source_count"] == 2
        assert group["corroboration_status"] == "independent_sources"
        assert group["is_truth_finding"] is False
        assert maelis_perception["knowledge_corroborations"] == []

        state = client.get(f"/api/sessions/{session_id}/state")
        assert state.status_code == 200, state.text
        brina_state = next(
            person for person in state.json()["participants"] if person["id"] == brina_id
        )
        assert len(brina_state["knowledge_corroborations"]) == 1
