"""Exercise both installation paths in a transaction-local, isolated PostgreSQL schema."""

from datetime import timedelta
from uuid import uuid4

import pytest
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.loader import MigrationLoader
from django.utils import timezone

from contracts.agent_management_v1 import POSITIONS


OLD = ("agent_service", "0002_remove_pool_last_project_attempt_conflicting_job_ids_and_more")
CURRENT = ("agent_service", "0003_fixed_positions")
FRESH = ("agent_service", "0001_squashed_0003_fixed_positions")
pytestmark = pytest.mark.django_db


@pytest.fixture
def isolated():
    # The enclosing Django test transaction rolls back the schema, search path and migrations.
    schema = "upgrade_" + uuid4().hex
    with connection.cursor() as cursor:
        cursor.execute(f"CREATE SCHEMA {schema}")
        cursor.execute(f"SET LOCAL search_path TO {schema}")
    return schema


def migrate(target):
    executor = MigrationExecutor(connection)
    if target == OLD:
        executor.loader = MigrationLoader(connection, replace_migrations=False)
    return executor.migrate([target]).apps


def assert_positions(apps):
    agents = apps.get_model("agent_service", "Agent").objects
    assert set(agents.values_list("role", flat=True)) == set(POSITIONS)
    assert agents.count() == 9
    tables = connection.introspection.table_names()
    assert not any(name in tables for name in ("agent_service_skill", "agent_service_skillversion", "agent_service_mount"))
    with pytest.raises(IntegrityError), transaction.atomic():
        agents.create(role="director")
    with pytest.raises(IntegrityError), transaction.atomic():
        agents.create(role="unsupported")


def test_new_install_has_no_legacy_tables_or_default_binding(isolated):
    apps = migrate(FRESH)
    assert_positions(apps)
    assert apps.get_model("agent_service", "AgentConfig").objects.filter(model_key="").count() == 9
    assert not apps.get_model("agent_service", "Agent").objects.filter(started=True).exists()
    with connection.cursor() as cursor:
        cursor.execute("SELECT to_regnamespace('agent_position_archive')")
        assert cursor.fetchone()[0] is None


def test_upgrade_preserves_history_and_models_and_refuses_active_or_unsettled_work(isolated):
    apps = migrate(OLD)

    def create(model, **fields):
        return apps.get_model("agent_service", model).objects.create(**fields)

    writer = create("Agent", started=True, config_version=2)
    skill = create("Skill")
    create("SkillVersion", skill=skill, version=1, name="Style", content="archived")
    create("Mount", agent=writer, skill=skill)
    for version in (1, 2):
        create("AgentConfig", agent=writer, version=version, name="短剧编剧", model_key=f"writer-{version}",
               model_name="Writer", prompt="archived custom prompt", skill_ids=[str(skill.id)])
    sound = create("Agent", started=True)
    create("AgentConfig", agent=sound, name="声音导演", model_key="sound", version=1)
    session = create("Session", agent=writer, name="saved", next_turn=2)
    fence = create("ExecutionFence", id=uuid4(), project_id=uuid4(), task_id=uuid4(), caller="workflow")
    deadline = timezone.now() + timedelta(minutes=5)
    receipt = create("RequestReceipt", execution=fence, step_key="draft", digest="test", expires_at=deadline)
    run = create("Run", receipt=receipt, session=session, pool=create("Pool", key="test"),
                 turn_no=1, snapshot={"prompt": "saved"}, reply="draft", deadline=deadline)
    with pytest.raises(RuntimeError, match="Settle active"):
        migrate(CURRENT)
    run.status = "succeeded"
    run.save(update_fields=["status"])
    attempt = create("Attempt", run=run, phase="answer", generation=1, state="unknown")
    with pytest.raises(RuntimeError, match="Settle active"):
        migrate(CURRENT)
    attempt.state, attempt.job_id = "completed", "pending"
    attempt.save()
    with pytest.raises(RuntimeError, match="Settle active"):
        migrate(CURRENT)
    attempt.registered = True
    attempt.save()
    assert "agent_service_skill" in connection.introspection.table_names()
    apps = migrate(CURRENT)
    assert_positions(apps)
    writer = apps.get_model("agent_service", "Agent").objects.get(pk=writer.pk)
    assert writer.role == "screenwriter" and writer.started and writer.config_version == 2
    assert writer.configs.get(version=2).model_key == "writer-2"
    assert writer.sessions.get(pk=session.pk).runs.get(pk=run.pk).reply == "draft"
    assert apps.get_model("agent_service", "Agent").objects.filter(
        pk=sound.pk, role="sound_director", started=False,
    ).exists()
    with connection.cursor() as cursor:
        cursor.execute("SELECT prompt FROM agent_position_archive.agent_service_agentconfig WHERE agent_id = %s",
                       [writer.pk])
        assert cursor.fetchall() == [("archived custom prompt",)] * 2
        cursor.execute("SELECT count(*) FROM agent_position_archive.agent_service_mount")
        assert cursor.fetchone()[0] == 1
        cursor.execute("""
            SELECT count(*) FROM pg_constraint
            WHERE connamespace = 'agent_position_archive'::regnamespace
              AND confrelid = 'agent_service_agent'::regclass
        """)
        assert cursor.fetchone()[0] == 0


def test_upgrade_does_not_guess_ambiguous_positions(isolated):
    apps = migrate(OLD)
    for name in ("短剧编剧", "编剧"):
        agent = apps.get_model("agent_service", "Agent").objects.create()
        apps.get_model("agent_service", "AgentConfig").objects.create(agent=agent, version=1, name=name)
    with pytest.raises(RuntimeError, match="Ambiguous"):
        migrate(CURRENT)
    assert apps.get_model("agent_service", "Agent").objects.count() == 2
