"""Upgrade fixed positions without modifying any conversation or provider evidence."""

from django.db import migrations, models
from django.db.models import Q


POSITIONS = {
    "screenwriter": "编剧", "script_reviewer": "剧本审核", "art_director": "美术总监",
    "director": "导演", "storyboard_director": "分镜导演", "image_producer": "图片制作",
    "video_producer": "视频制作", "sound_director": "配音音效", "quality_reviewer": "质量审核",
}
ALIASES = {
    **{key: key for key in POSITIONS},
    **{name: key for key, name in POSITIONS.items()},
    "短剧编剧": "screenwriter", "声音导演": "sound_director", "后期剪辑": "quality_reviewer",
    "postproduction_editor": "quality_reviewer", "图片审核": "quality_reviewer",
}


def bind_positions(apps, schema_editor):
    db = schema_editor.connection.alias
    agents = apps.get_model("agent_service", "Agent").objects.using(db)
    configs = apps.get_model("agent_service", "AgentConfig").objects.using(db)
    runs = apps.get_model("agent_service", "Run").objects.using(db)
    attempts = apps.get_model("agent_service", "Attempt").objects.using(db)
    # ADD COLUMN serializes admissions. Exclude in-flight worker updates too.
    schema_editor.execute("LOCK TABLE agent_service_run, agent_service_attempt IN SHARE MODE NOWAIT")
    pending = Q(state__in=("intent", "submitted", "unknown", "disputed")) | (
        ~Q(state="resolved") & (Q(registration_error__gt="") | (Q(job_id__gt="") & Q(registered=False)))
    )
    if runs.exclude(status__in=("succeeded", "failed", "expired")).exists() or attempts.filter(pending).exists():
        raise RuntimeError("Settle active Agent runs and verify outstanding provider attempts before upgrading.")
    bindings = {}
    for agent in agents.all():
        config = configs.get(agent=agent, version=agent.config_version)
        role = ALIASES.get(config.name.strip())
        if not role or role in bindings:
            raise RuntimeError(
                f"Ambiguous legacy Agent {agent.pk}. Resolve position names and duplicates before upgrading."
            )
        bindings[role] = agent
    for role in POSITIONS:
        agent = bindings.get(role)
        if agent:
            agent.role = role
            if role in ("sound_director", "quality_reviewer"):
                agent.started = False
            agent.save(using=db, update_fields=["role", "started"])
        else:
            agents.create(role=role)
    schema_editor.execute("SET CONSTRAINTS ALL IMMEDIATE")


def archive_config(apps, schema_editor):
    # Move intact originals out of the live schema. A pre-existing archive aborts the upgrade.
    schema_editor.execute("CREATE SCHEMA agent_position_archive")
    for table in ("agentconfig", "skill", "skillversion", "mount"):
        schema_editor.execute(f"ALTER TABLE agent_service_{table} SET SCHEMA agent_position_archive")
    # Keep all internal relationships. Old config and mount reference a frozen identity copy.
    schema_editor.execute("CREATE TABLE agent_position_archive.agents AS TABLE agent_service_agent")
    schema_editor.execute("ALTER TABLE agent_position_archive.agents ADD PRIMARY KEY (id)")
    for table in ("agentconfig", "mount"):
        archived = f"agent_position_archive.agent_service_{table}"
        with schema_editor.connection.cursor() as cursor:
            cursor.execute("""
                SELECT conname FROM pg_constraint
                WHERE conrelid = %s::regclass AND confrelid = 'agent_service_agent'::regclass
            """, [archived])
            [(constraint,)] = cursor.fetchall()
        schema_editor.execute(f"""
            ALTER TABLE {archived}
            DROP CONSTRAINT {schema_editor.quote_name(constraint)},
            ADD FOREIGN KEY (agent_id) REFERENCES agent_position_archive.agents(id)
        """)


def copy_models(apps, schema_editor):
    schema_editor.execute("""
        INSERT INTO agent_service_agentconfig (agent_id, version, model_key)
        SELECT agent_id, version, model_key FROM agent_position_archive.agent_service_agentconfig
    """)
    seed_missing(apps, schema_editor)


def seed_missing(apps, schema_editor):
    db = schema_editor.connection.alias
    agents = apps.get_model("agent_service", "Agent").objects.using(db)
    configs = apps.get_model("agent_service", "AgentConfig").objects.using(db)
    for role in POSITIONS:
        agent, _ = agents.get_or_create(role=role)
        configs.get_or_create(agent=agent, version=agent.config_version, defaults={"model_key": ""})


class Migration(migrations.Migration):
    dependencies = [("agent_service", "0002_remove_pool_last_project_attempt_conflicting_job_ids_and_more")]

    operations = [
        migrations.AddField("agent", "role", models.CharField(max_length=50, null=True)),
        migrations.RunPython(bind_positions),
        migrations.AlterField(
            "agent", "role", models.CharField(max_length=50, unique=True, choices=POSITIONS, editable=False),
        ),
        migrations.AddConstraint("agent", models.CheckConstraint(
            condition=Q(role__in=tuple(POSITIONS)), name="agent_fixed_position",
        )),
        migrations.SeparateDatabaseAndState(
            database_operations=[migrations.RunPython(archive_config)],
            state_operations=[
                migrations.DeleteModel("Mount"),
                migrations.DeleteModel("SkillVersion"),
                migrations.DeleteModel("Skill"),
                migrations.DeleteModel("AgentConfig"),
            ],
        ),
        migrations.CreateModel("AgentConfig", fields=[
            ("id", models.BigAutoField(primary_key=True, auto_created=True, serialize=False, verbose_name="ID")),
            ("version", models.PositiveIntegerField()),
            ("model_key", models.CharField(max_length=100, blank=True)),
            ("agent", models.ForeignKey("agent_service.Agent", related_name="configs", on_delete=models.CASCADE)),
        ], options={"constraints": [
            models.UniqueConstraint(fields=("agent", "version"), name="agent_config_version_unique"),
        ]}),
        migrations.RunPython(copy_models),
    ]
