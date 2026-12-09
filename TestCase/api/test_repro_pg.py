import pytest

def test_pg_probe(pg_client) -> None:
    print("log rows:", pg_client.query("SELECT count(*) FROM task_run_logs"))
    print("runs recent:", pg_client.query(
        "SELECT id, phase, created_at FROM pipeline_runs ORDER BY created_at DESC LIMIT 3"))
    print("cols:", pg_client.query(
        "SELECT column_name FROM information_schema.columns WHERE table_name='task_run_logs' ORDER BY ordinal_position"))
    assert False
