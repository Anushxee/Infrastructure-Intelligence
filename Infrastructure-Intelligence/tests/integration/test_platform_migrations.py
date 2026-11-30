"""Stage 4 - database schema, migration runner, integrity constraints."""
import shutil, uuid
from pathlib import Path
import psycopg, pytest
from psycopg.types.json import Jsonb
from conftest import temp_database
from ii_platform.db import MigrationError, apply_migrations, applied_versions, connect, reset_database

ROOT = Path(__file__).resolve().parents[2]
SPEC_TABLES = {"incidents", "incident_events", "anomalies", "evidence", "hypotheses", "tasks", "comments", "audit_log", "idempotency_keys", "scenarios", "scenario_runs", "evaluations", "telemetry_samples"}
U = lambda: str(uuid.uuid4())
NOW = "now()"


def incident(db, status="DETECTED", priority="HIGH", **kw):
    iid = U(); cols = {"id": iid, "title": "t", "status": status, "priority": priority, "detected_at": "2026-10-03T08:00:00Z", "response_target_minutes": 10,
                       "response_deadline": "2026-10-03T08:10:00Z", "priority_source": "manual", **kw}
    db.execute(f"INSERT INTO incidents({','.join(cols)}) VALUES ({','.join('%s' for _ in cols)})", list(cols.values()))
    return iid


def event(db, iid, seq, event_id=None):
    db.execute("INSERT INTO incident_events(incident_id,event_id,event_type,sequence,occurred_at,payload,producer,correlation_id) VALUES (%s,%s,'X',%s,now(),'{}','t',%s)", (iid, event_id or U(), seq, U()))


def test_all_spec_tables_plus_documented_additions_exist(db):
    have = {r["tablename"] for r in db.execute("SELECT tablename FROM pg_tables WHERE schemaname='public'").fetchall()}
    assert SPEC_TABLES <= have and {"raw_events", "actions", "schema_migrations"} <= have


def test_spec_indexes_exist(db):
    idx = {r["indexname"] for r in db.execute("SELECT indexname FROM pg_indexes WHERE schemaname='public'").fetchall()}
    assert {"idx_incidents_status_priority", "idx_incident_events_incident_sequence", "idx_hypotheses_incident_score", "idx_telemetry_samples_service_metric_time"} <= idx


def test_migrations_are_idempotent(db):
    assert apply_migrations(db) == [] and list(applied_versions(db)) == ["0001", "0002", "0003", "0004", "0005", "0006", "0007", "0008"]


def test_modified_applied_migration_is_rejected(tmp_path):
    shutil.copytree(ROOT / "database" / "migrations", tmp_path / "m")
    with temp_database(migrate=False) as url, connect(url) as c:
        assert apply_migrations(c, tmp_path / "m") == ["0001", "0002", "0003", "0004", "0005", "0006", "0007", "0008"]
        (tmp_path / "m" / "0001_incident_platform.sql").write_text("-- tampered\n" + (tmp_path / "m" / "0001_incident_platform.sql").read_text())
        with pytest.raises(MigrationError, match="checksum"):
            apply_migrations(c, tmp_path / "m")


def test_bad_filename_and_duplicate_version_rejected(tmp_path):
    (tmp_path / "bad.sql").write_text("select 1")
    with temp_database(migrate=False) as url, connect(url) as c:
        with pytest.raises(MigrationError, match="filename"):
            apply_migrations(c, tmp_path)
        (tmp_path / "bad.sql").unlink(); (tmp_path / "0001_a.sql").write_text("select 1"); (tmp_path / "0001_b.sql").write_text("select 2")
        with pytest.raises(MigrationError, match="duplicate"):
            apply_migrations(c, tmp_path)


def test_failed_migration_leaves_no_partial_state(tmp_path):
    (tmp_path / "0001_x.sql").write_text("CREATE TABLE ok_table(a int); CREATE TABLE ok_table(a int);")
    with temp_database(migrate=False) as url, connect(url) as c:
        with pytest.raises(psycopg.Error):
            apply_migrations(c, tmp_path)
        assert c.execute("SELECT to_regclass('ok_table') IS NULL AS gone").fetchone()["gone"] and applied_versions(c) == {}


def test_reset_requires_explicit_confirmation(db):
    with pytest.raises(MigrationError):
        reset_database(db)
    with temp_database() as url, connect(url) as c:
        reset_database(c, confirm=True)
        assert c.execute("SELECT to_regclass('incidents') IS NULL AS gone").fetchone()["gone"]
        assert apply_migrations(c) == ["0001", "0002", "0003", "0004", "0005", "0006", "0007", "0008"]


# ---------------------------------------------------------------- integrity constraints (invalid states are impossible, even for buggy app code)
@pytest.mark.parametrize("kw", [{"status": "DONE"}, {"priority": "URGENT"}, {"response_target_minutes": 15}, {"priority_source": "vibes"}, {"confidence": 1.5}, {"title": ""}, {"version": 0}])
def test_invalid_incident_values_rejected(db, kw):
    with pytest.raises(psycopg.errors.CheckViolation):
        incident(db, **kw)


def test_resolved_at_iff_resolved(db):
    with pytest.raises(psycopg.errors.CheckViolation):
        incident(db, status="RESOLVED")                                   # resolved but no resolved_at
    with pytest.raises(psycopg.errors.CheckViolation):
        incident(db, status="INVESTIGATING", resolved_at="2026-10-03T09:00:00Z")
    incident(db, status="RESOLVED", resolved_at="2026-10-03T09:00:00Z")


def test_event_sequence_unique_per_incident_but_independent_across_incidents(db):
    a, b = incident(db), incident(db)
    event(db, a, 1); event(db, a, 2); event(db, b, 1)
    with pytest.raises(psycopg.errors.UniqueViolation):
        event(db, a, 2)


def test_event_id_globally_unique_for_idempotency(db):
    a, b, eid = incident(db), incident(db), U()
    event(db, a, 1, eid)
    with pytest.raises(psycopg.errors.UniqueViolation):
        event(db, b, 1, eid)


def test_event_log_is_append_only(db):
    a = incident(db); event(db, a, 1)
    with pytest.raises(psycopg.Error, match="append-only"):
        db.execute("UPDATE incident_events SET payload='{\"x\":1}'")


def test_deleting_an_incident_cascades_to_its_children_but_keeps_anomalies_and_audit(db):
    a = incident(db); event(db, a, 1)
    db.execute("INSERT INTO comments(id,incident_id,author,body) VALUES (%s,%s,'a','b')", (U(), a))
    db.execute("INSERT INTO anomalies(id,incident_id,service_id,metric,observed_value,severity,confidence,observed_at,payload) VALUES (%s,%s,'s','m',1,'low',.5,now(),'{}')", (U(), a))
    db.execute("INSERT INTO audit_log(incident_id,actor,action,result) VALUES (%s,'a','X','OK')", (a,))
    db.execute("DELETE FROM incidents WHERE id=%s", (a,))
    n = lambda t: db.execute(f"SELECT count(*) c FROM {t}").fetchone()["c"]
    assert (n("incident_events"), n("comments")) == (0, 0) and (n("anomalies"), n("audit_log")) == (1, 1)


def test_task_completed_iff_done(db):
    a = incident(db)
    with pytest.raises(psycopg.errors.CheckViolation):
        db.execute("INSERT INTO tasks(id,incident_id,title,status,assignee) VALUES (%s,%s,'t','DONE','bob')", (U(), a))
    with pytest.raises(psycopg.errors.CheckViolation):
        db.execute("INSERT INTO tasks(id,incident_id,title,status,completed_at) VALUES (%s,%s,'t','OPEN',now())", (U(), a))
    db.execute("INSERT INTO tasks(id,incident_id,title,status,assignee,completed_at) VALUES (%s,%s,'t','DONE','bob',now())", (U(), a))


def test_self_approval_of_risky_action_is_blocked_by_the_database(db):
    a = incident(db)

    def ins(risk, approver, seq):
        aid = U()
        policy = "low-risk-auto" if risk == "low" else "two-person-admin"
        with db.transaction():                                  # migration 0003 also requires the durable incident events before COMMIT
            for n, t in enumerate(("ACTION_REQUESTED", "ACTION_APPROVED")):
                db.execute("INSERT INTO incident_events(incident_id,event_id,event_type,sequence,occurred_at,payload,producer,correlation_id) VALUES (%s,%s,%s,%s,now(),%s,'t',%s)",
                           (a, U(), t, seq + n, Jsonb({"action_id": aid}), U()))
            db.execute("INSERT INTO actions(id,incident_id,action_type,risk_level,status,requested_by,approved_by,approved_at,reason,approval_policy,expires_at) "
                       "VALUES (%s,%s,'x',%s,'APPROVED','alice',%s,now(),'why',%s,now()+interval '5 min')", (aid, a, risk, approver, policy))
    with pytest.raises(psycopg.errors.CheckViolation):
        ins("high", "alice", 1)
    ins("high", "bob", 3); ins("low", "alice", 5)


def test_evidence_provenance_and_hypothesis_confidence_checked(db):
    a = incident(db)
    with pytest.raises(psycopg.errors.CheckViolation):
        db.execute("INSERT INTO evidence(id,incident_id,evidence_type,source_ref,payload,provenance) VALUES (%s,%s,'metric','r','{}','guess')", (U(), a))
    with pytest.raises(psycopg.errors.CheckViolation):
        db.execute("INSERT INTO hypotheses(id,incident_id,entity_id,score,confidence,reasons,rank) VALUES (%s,%s,'e',.5,1.4,'[]',1)", (U(), a))


def test_task_is_open_if_and_only_if_unassigned(db):
    a = incident(db)
    ins = lambda status, assignee: db.execute("INSERT INTO tasks(id,incident_id,title,status,assignee) VALUES (%s,%s,'t',%s,%s)", (U(), a, status, assignee))
    for status, assignee in [("OPEN", "bob"), ("ASSIGNED", None), ("IN_PROGRESS", None), ("BLOCKED", None)]:
        with pytest.raises(psycopg.errors.CheckViolation):
            ins(status, assignee)
    ins("OPEN", None); ins("ASSIGNED", "bob"); ins("BLOCKED", "bob")
