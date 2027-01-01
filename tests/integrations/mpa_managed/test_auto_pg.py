# Copyright (c) 2025 Beijing Volcano Engine Technology Co., Ltd. and/or its affiliates.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Offline contracts for STS-backed shared PG bootstrap."""

import asyncio
import copy
import hashlib
import json
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
import yaml

from tests.integrations.mpa_managed.test_config import profile_file
from veadk.integrations.mpa.managed.config import (
    load_profile,
    with_creation_resources,
    ConfigurationError,
)


def auto_profile(tmp_path, monkeypatch):
    path = profile_file(
        tmp_path,
        monkeypatch,
        postgres={
            "mode": "auto",
            "bootstrap-path": str(tmp_path / "bootstrap.sqlite3"),
        },
    )
    monkeypatch.delenv("TEST_MPA_ADMIN")
    monkeypatch.delenv("TEST_MPA_REGISTRY")
    return path


def test_auto_config_needs_no_pg_secrets_and_rejects_pg_inputs(tmp_path, monkeypatch):
    profile = load_profile(auto_profile(tmp_path, monkeypatch))
    assert profile.summary()["postgresMode"] == "auto"
    assert profile.summary()["pgHost"] == ""
    assert profile.admin_url == profile.shared_url == ""
    with pytest.raises(ConfigurationError):
        with_creation_resources(
            profile, {"pgHost": "database.example", "pgPort": "5432"}
        )


def test_auto_flat_config_ignores_legacy_pg_placeholders(tmp_path, monkeypatch):
    path = auto_profile(tmp_path, monkeypatch)
    data = yaml.safe_load(path.read_text())
    data["managed"].pop("from-runtime")
    data.update(
        image="registry.example/mpa:v1",
        **{
            "pg-password": "${NO_SUCH_SECRET}",
            "model-provider": "openai",
            "model-api-base": "https://model.example",
            "model-api-key": "fake",
            "model-name": "model",
        },
    )
    path.write_text(yaml.safe_dump(data))
    assert load_profile(path).summary()["configured"] is True


def workspace(name, ident):
    return dict(
        workspace_id=ident,
        workspace_name=name,
        account_id="account",
        region_id="cn-beijing",
        project_name="default",
        engine_version="PostgreSQL_17",
        workspace_status="Running",
        workspace_tags=[],
    )


class FakePG:
    def __init__(self):
        self.rows = {}
        self.created = 0
        self.fail = False

    async def find(self, project, name):
        return [
            copy.deepcopy(r) for r in self.rows.values() if r["workspace_name"] == name
        ]

    async def detail(self, ident):
        return copy.deepcopy(self.rows[ident])

    async def create(self, name, project, tags):
        self.created += 1
        if self.fail:
            raise TimeoutError()
        ident = "ws-" + str(self.created)
        self.rows[ident] = workspace(name, ident)
        self.rows[ident]["workspace_tags"] = [
            {"key": k, "value": v} for k, v in tags.items()
        ]
        return ident

    async def connection(self, ident):
        return f"postgresql://user_admin:fake@{ident}.example:5432/aidb?sslmode=require"


def recovery_setup(tmp_path, monkeypatch, provider="volcengine"):
    from veadk.integrations.mpa.managed.pg_bootstrap import BootstrapStore

    region = "cn-beijing" if provider == "volcengine" else "ap-southeast-1"
    profile = load_profile(auto_profile(tmp_path, monkeypatch))
    profile = replace(
        profile, region=region, values={**profile.values, "cloud_provider": provider}
    )
    assert profile.managed.postgres is not None
    profile.managed.postgres = profile.managed.postgres.model_copy(
        update={"timeout_seconds": 2}
    )
    monkeypatch.setattr(
        "veadk.integrations.mpa.managed.pg_bootstrap.initialize_admin_database",
        AsyncMock(),
    )

    class RegionalPG(FakePG):
        async def create(self, name, project, tags):
            await asyncio.sleep(0)
            ident = await super().create(name, project, tags)
            self.rows[ident]["region_id"] = region
            return ident

    store = BootstrapStore(profile.managed.postgres.bootstrap_path)
    scope = hashlib.sha256(
        json.dumps(["account", region, "default"]).encode()
    ).hexdigest()[:32]
    return profile, RegionalPG(), store, scope


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["volcengine", "byteplus"])
@pytest.mark.parametrize("purpose", ["admin", "business"])
@pytest.mark.parametrize("returned_id", [False, True])
async def test_terminal_create_failure_releases_shared_bootstrap_for_retry(
    tmp_path, monkeypatch, provider, purpose, returned_id
):
    from veadk.integrations.mpa.managed.database import DeploymentError
    from veadk.integrations.mpa.managed.pg_bootstrap import prepare_postgres
    from veadk.integrations.mpa.managed.pg_cloud import PGCloudError

    profile, cloud, store, scope = recovery_setup(tmp_path, monkeypatch, provider)
    create = cloud.create
    failed_id = ""

    async def failed(name, project, tags):
        nonlocal failed_id
        ident = await create(name, project, tags)
        if tags["veadk-pg-purpose"] == purpose:
            failed_id = ident
            cloud.rows[ident].update(workspace_status="CreateFailed", workspace_tags=[])
            if not returned_id:
                raise PGCloudError("create_workspace", "InternalError")
        return ident

    monkeypatch.setattr(cloud, "create", failed)
    with pytest.raises(DeploymentError):
        await prepare_postgres(profile, cloud, "account")
    cloud.create = create
    first, second = await asyncio.gather(
        prepare_postgres(profile, cloud, "account"),
        prepare_postgres(profile, cloud, "account"),
    )
    assert cloud.created == 3
    assert first.shared_url == second.shared_url
    assert first.admin_url == second.admin_url
    assert cloud.rows[failed_id]["workspace_status"] == "CreateFailed"
    assert failed_id in store.failed_ids(scope, purpose)
    assert store.read(scope, purpose)[1] != failed_id


@pytest.mark.asyncio
async def test_retired_failure_cannot_resolve_a_new_uncertain_create(
    tmp_path, monkeypatch
):
    from veadk.integrations.mpa.managed.database import DeploymentError
    from veadk.integrations.mpa.managed.pg_bootstrap import prepare_postgres

    profile, cloud, store, scope = recovery_setup(tmp_path, monkeypatch)
    old = workspace("mpa_admin_workspace", "old-failed")
    old["workspace_status"] = "CreateFailed"
    cloud.rows["old-failed"] = old
    cloud.fail = True
    with pytest.raises(DeploymentError, match="uncertain"):
        await prepare_postgres(profile, cloud, "account")
    assert store.failed_ids(scope, "admin") == {"old-failed"}
    cloud.fail = False
    with pytest.raises(DeploymentError, match="uncertain"):
        await prepare_postgres(profile, cloud, "account")
    assert cloud.created == 1


@pytest.mark.asyncio
async def test_discovered_owned_metadata_enters_readiness_wait(tmp_path, monkeypatch):
    from veadk.integrations.mpa.managed.database import DeploymentError
    from veadk.integrations.mpa.managed.pg_bootstrap import prepare_postgres

    profile, cloud, _, _ = recovery_setup(tmp_path, monkeypatch)
    create, detail = cloud.create, cloud.detail

    async def lost(*args):
        await create(*args)
        raise TimeoutError()

    monkeypatch.setattr(cloud, "create", lost)
    with pytest.raises(DeploymentError, match="uncertain"):
        await prepare_postgres(profile, cloud, "account")
    cloud.create = create
    find = cloud.find

    async def missing_tags(project, name):
        rows = await find(project, name)
        for row in rows:
            row["workspace_tags"] = []
        return rows

    cloud.find = missing_tags
    cloud.detail = AsyncMock(side_effect=detail)
    resolved = await prepare_postgres(profile, cloud, "account")
    assert resolved.managed.postgres.admin_workspace_id == "ws-1"
    assert cloud.created == 2
    assert cloud.detail.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit", [False, True])
async def test_failed_discovery_does_not_relax_scope_or_present_tags(
    tmp_path, monkeypatch, explicit
):
    from veadk.integrations.mpa.managed.database import DeploymentError
    from veadk.integrations.mpa.managed.pg_bootstrap import prepare_postgres

    profile, cloud, store, scope = recovery_setup(tmp_path, monkeypatch)
    row = workspace("mpa_admin_workspace", "foreign")
    row.update(
        workspace_status="CreateFailed",
        workspace_tags=[{"key": "veadk-pg-scope", "value": "another-scope"}],
    )
    cloud.rows["foreign"] = row
    if explicit:
        assert profile.managed.postgres is not None
        profile.managed.postgres.admin_workspace_id = "foreign"
    with pytest.raises(DeploymentError):
        await prepare_postgres(profile, cloud, "account")
    assert cloud.created == 0
    assert store.read(scope, "admin") is None


@pytest.mark.asyncio
async def test_explicit_failed_workspace_is_not_replaced(tmp_path, monkeypatch):
    from veadk.integrations.mpa.managed.database import DeploymentError
    from veadk.integrations.mpa.managed.pg_bootstrap import prepare_postgres

    profile, cloud, store, scope = recovery_setup(tmp_path, monkeypatch)
    row = workspace("mpa_admin_workspace", "explicit")
    row["workspace_status"] = "CreateFailed"
    cloud.rows["explicit"] = row
    assert profile.managed.postgres is not None
    profile.managed.postgres.admin_workspace_id = "explicit"
    with pytest.raises(DeploymentError):
        await prepare_postgres(profile, cloud, "account")
    assert cloud.created == 0
    assert store.failed_ids(scope, "admin") == set()


@pytest.mark.asyncio
async def test_multiple_failed_candidates_do_not_resolve_uncertain_intent(
    tmp_path, monkeypatch
):
    from veadk.integrations.mpa.managed.database import DeploymentError
    from veadk.integrations.mpa.managed.pg_bootstrap import prepare_postgres

    profile, cloud, store, scope = recovery_setup(tmp_path, monkeypatch)
    store.save(
        scope, "admin", json.dumps(["mpa_admin_workspace", "PostgreSQL_17"]), "", True
    )
    for ident in ("failed-one", "failed-two"):
        row = workspace("mpa_admin_workspace", ident)
        row["workspace_status"] = "CreateFailed"
        cloud.rows[ident] = row
    with pytest.raises(DeploymentError, match="Multiple"):
        await prepare_postgres(profile, cloud, "account")
    assert cloud.created == 0
    assert store.failed_ids(scope, "admin") == set()
    assert store.read(scope, "admin")[2] == 1


@pytest.mark.asyncio
async def test_new_terminal_failure_stops_without_repurchase(tmp_path, monkeypatch):
    from veadk.integrations.mpa.managed.database import DeploymentError
    from veadk.integrations.mpa.managed.pg_bootstrap import prepare_postgres

    profile, cloud, store, scope = recovery_setup(tmp_path, monkeypatch)
    create = cloud.create

    async def failed(*args):
        ident = await create(*args)
        cloud.rows[ident].update(workspace_status="CreateFailed", workspace_tags=[])
        return ident

    monkeypatch.setattr(cloud, "create", failed)
    with pytest.raises(DeploymentError, match="creation failed"):
        await prepare_postgres(profile, cloud, "account")
    assert cloud.created == 1
    assert store.read(scope, "admin") is None
    assert store.failed_ids(scope, "admin") == {"ws-1"}


@pytest.mark.asyncio
async def test_operational_failure_of_used_workspace_is_never_replaced(
    tmp_path, monkeypatch
):
    from veadk.integrations.mpa.managed.database import DeploymentError
    from veadk.integrations.mpa.managed.pg_bootstrap import prepare_postgres

    profile, cloud, store, scope = recovery_setup(tmp_path, monkeypatch)
    await prepare_postgres(profile, cloud, "account")
    cloud.rows["ws-1"]["workspace_status"] = "Failed"
    with pytest.raises(DeploymentError):
        await prepare_postgres(profile, cloud, "account")
    assert cloud.created == 2
    assert store.read(scope, "admin")[1] == "ws-1"
    assert store.failed_ids(scope, "admin") == set()


@pytest.mark.asyncio
async def test_creating_workspace_with_present_conflict_fails_immediately(
    tmp_path, monkeypatch
):
    from veadk.integrations.mpa.managed.database import DeploymentError
    from veadk.integrations.mpa.managed.pg_bootstrap import prepare_postgres

    profile, cloud, store, scope = recovery_setup(tmp_path, monkeypatch)
    row = workspace("mpa_admin_workspace", "pending")
    row.update(
        workspace_status="Creating",
        workspace_tags=[{"key": "veadk-pg-scope", "value": "another-scope"}],
    )
    cloud.rows["pending"] = row
    store.save(
        scope,
        "admin",
        json.dumps(["mpa_admin_workspace", "PostgreSQL_17"]),
        "pending",
        True,
    )
    with pytest.raises(DeploymentError, match="ownership tags differ"):
        await prepare_postgres(profile, cloud, "account")
    assert cloud.created == 0
    assert store.read(scope, "admin")[1] == "pending"


@pytest.mark.asyncio
@pytest.mark.parametrize("identity_conflict", [False, True])
async def test_missing_metadata_does_not_hide_other_present_conflicts(
    tmp_path, monkeypatch, identity_conflict
):
    from veadk.integrations.mpa.managed.database import DeploymentError
    from veadk.integrations.mpa.managed.pg_bootstrap import prepare_postgres

    profile, cloud, store, scope = recovery_setup(tmp_path, monkeypatch)
    row = workspace("mpa_admin_workspace", "pending")
    row.update(
        workspace_status="Creating",
        workspace_tags=[{"key": "veadk-pg-purpose", "value": "wrong-purpose"}],
    )
    if identity_conflict:
        row.update(account_id="", region_id="foreign")
    cloud.rows["pending"] = row
    store.save(
        scope,
        "admin",
        json.dumps(["mpa_admin_workspace", "PostgreSQL_17"]),
        "pending",
        True,
    )
    with pytest.raises(DeploymentError, match="differs|differ"):
        await prepare_postgres(profile, cloud, "account")
    assert cloud.created == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field,value",
    [
        ("account_id", "foreign"),
        ("region_id", "foreign"),
        ("project_name", "foreign"),
        ("engine_version", "PostgreSQL_16"),
        ("account_id", ""),
        ("workspace_id", ""),
    ],
)
async def test_failed_resource_requires_complete_matching_identity(
    tmp_path, monkeypatch, field, value
):
    from veadk.integrations.mpa.managed.database import DeploymentError
    from veadk.integrations.mpa.managed.pg_bootstrap import prepare_postgres

    profile, cloud, store, scope = recovery_setup(tmp_path, monkeypatch)
    row = workspace("mpa_admin_workspace", "failed")
    row.update(workspace_status="CreateFailed", **{field: value})
    cloud.rows["failed"] = row
    with pytest.raises(DeploymentError):
        await prepare_postgres(profile, cloud, "account")
    assert cloud.created == 0
    assert store.failed_ids(scope, "admin") == set()


@pytest.mark.asyncio
async def test_retired_resource_cannot_be_silently_readopted(tmp_path, monkeypatch):
    from veadk.integrations.mpa.managed.database import DeploymentError
    from veadk.integrations.mpa.managed.pg_bootstrap import prepare_postgres

    profile, cloud, store, scope = recovery_setup(tmp_path, monkeypatch)
    row = workspace("mpa_admin_workspace", "old-failed")
    row["workspace_status"] = "CreateFailed"
    cloud.rows["old-failed"] = row
    cloud.fail = True
    with pytest.raises(DeploymentError):
        await prepare_postgres(profile, cloud, "account")
    cloud.rows["old-failed"]["workspace_status"] = "Running"
    cloud.fail = False
    with pytest.raises(DeploymentError, match="state changed"):
        await prepare_postgres(profile, cloud, "account")
    assert cloud.created == 1
    assert store.read(scope, "admin")[1] == ""


@pytest.mark.asyncio
async def test_failed_detail_api_error_does_not_release_uncertain_intent(
    tmp_path, monkeypatch
):
    from veadk.integrations.mpa.managed.database import DeploymentError
    from veadk.integrations.mpa.managed.pg_bootstrap import prepare_postgres
    from veadk.integrations.mpa.managed.pg_cloud import PGCloudError

    profile, cloud, store, scope = recovery_setup(tmp_path, monkeypatch)
    row = workspace("mpa_admin_workspace", "failed")
    row["workspace_status"] = "CreateFailed"
    cloud.rows["failed"] = row
    store.save(
        scope, "admin", json.dumps(["mpa_admin_workspace", "PostgreSQL_17"]), "", True
    )
    cloud.detail = AsyncMock(side_effect=PGCloudError("detail", "AccessDenied"))
    with pytest.raises(DeploymentError):
        await prepare_postgres(profile, cloud, "account")
    assert cloud.created == 0
    assert store.failed_ids(scope, "admin") == set()
    assert store.read(scope, "admin")[2] == 1


@pytest.mark.asyncio
async def test_cancellation_during_replacement_keeps_new_uncertain_intent(
    tmp_path, monkeypatch
):
    from veadk.integrations.mpa.managed.database import DeploymentError
    from veadk.integrations.mpa.managed.pg_bootstrap import prepare_postgres

    profile, cloud, store, scope = recovery_setup(tmp_path, monkeypatch)
    row = workspace("mpa_admin_workspace", "old-failed")
    row["workspace_status"] = "CreateFailed"
    cloud.rows["old-failed"] = row
    entered = asyncio.Event()
    create = cloud.create

    async def pending(*args):
        entered.set()
        await asyncio.Future()

    monkeypatch.setattr(cloud, "create", pending)
    task = asyncio.create_task(prepare_postgres(profile, cloud, "account"))
    await asyncio.wait_for(entered.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    cloud.create = create
    with pytest.raises(DeploymentError, match="uncertain"):
        await prepare_postgres(profile, cloud, "account")
    assert cloud.created == 0
    assert store.failed_ids(scope, "admin") == {"old-failed"}
    assert store.read(scope, "admin")[2] == 1


@pytest.mark.asyncio
async def test_healthy_candidate_is_reused_alongside_old_creation_failure(
    tmp_path, monkeypatch
):
    from veadk.integrations.mpa.managed.pg_bootstrap import prepare_postgres

    profile, cloud, store, scope = recovery_setup(tmp_path, monkeypatch)
    failed = workspace("mpa_admin_workspace", "old-failed")
    failed["workspace_status"] = "CreateFailed"
    cloud.rows["old-failed"] = failed
    healthy = await cloud.create(
        "mpa_admin_workspace",
        "default",
        {"veadk-pg-scope": scope, "veadk-pg-purpose": "admin"},
    )
    store.save(
        scope, "admin", json.dumps(["mpa_admin_workspace", "PostgreSQL_17"]), "", True
    )
    resolved = await prepare_postgres(profile, cloud, "account")
    assert resolved.managed.postgres.admin_workspace_id == healthy
    assert cloud.created == 2
    assert store.failed_ids(scope, "admin") == {"old-failed"}


def test_retirement_upgrades_old_state_and_isolates_other_scopes(tmp_path):
    import sqlite3
    from veadk.integrations.mpa.managed.pg_bootstrap import BootstrapStore

    path = tmp_path / "old-bootstrap.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TABLE workspaces (scope TEXT, purpose TEXT, config TEXT NOT NULL, workspace_id TEXT NOT NULL, intent INTEGER NOT NULL, PRIMARY KEY(scope,purpose))"
        )
        db.execute(
            "INSERT INTO workspaces VALUES (?,?,?,?,?)",
            ("scope", "admin", "config", "failed", 1),
        )
        db.execute(
            "INSERT INTO workspaces VALUES (?,?,?,?,?)",
            ("scope", "business", "config", "healthy", 1),
        )
        db.execute(
            "INSERT INTO workspaces VALUES (?,?,?,?,?)",
            ("other-scope", "admin", "config", "other", 1),
        )
    store = BootstrapStore(path)
    store.retire_failed("scope", "admin", "failed", clear_intent=True)
    reopened = BootstrapStore(path)
    assert reopened.read("scope", "admin") is None
    assert reopened.failed_ids("scope", "admin") == {"failed"}
    assert reopened.read("scope", "business")[1] == "healthy"
    assert reopened.read("other-scope", "admin")[1] == "other"
    assert reopened.failed_ids("other-scope", "admin") == set()


@pytest.mark.asyncio
async def test_auto_waits_for_new_workspace_metadata_to_be_visible(
    tmp_path, monkeypatch
):
    from veadk.integrations.mpa.managed.pg_bootstrap import prepare_postgres

    class DelayedMetadataPG(FakePG):
        def __init__(self):
            super().__init__()
            self.reads = {}

        async def detail(self, ident):
            self.reads[ident] = self.reads.get(ident, 0) + 1
            row = await super().detail(ident)
            if self.reads[ident] == 1:
                row["workspace_tags"] = []
            return row

    cloud = DelayedMetadataPG()
    profile = load_profile(auto_profile(tmp_path, monkeypatch))
    init = AsyncMock()
    monkeypatch.setattr(
        "veadk.integrations.mpa.managed.pg_bootstrap.initialize_admin_database", init
    )
    original_sleep = asyncio.sleep

    async def instant_sleep(_):
        await original_sleep(0)

    monkeypatch.setattr(
        "veadk.integrations.mpa.managed.pg_bootstrap.asyncio.sleep", instant_sleep
    )
    resolved = await prepare_postgres(profile, cloud, "account")
    assert resolved.managed.postgres.business_workspace_id == "ws-2"
    assert cloud.reads == {"ws-1": 2, "ws-2": 2}
    assert init.await_count == 1


@pytest.mark.asyncio
async def test_auto_waits_for_new_workspace_detail_then_rejects_wrong_owner(
    tmp_path, monkeypatch
):
    from veadk.integrations.mpa.managed.database import DeploymentError
    from veadk.integrations.mpa.managed.pg_bootstrap import prepare_postgres
    from veadk.integrations.mpa.managed.pg_cloud import PGCloudError

    class DelayedDetailPG(FakePG):
        def __init__(self):
            super().__init__()
            self.reads = {}
            self.wrong_owner = False

        async def detail(self, ident):
            self.reads[ident] = self.reads.get(ident, 0) + 1
            if self.reads[ident] == 1:
                raise PGCloudError("DescribeWorkspaceDetail", "ResourceNotFound")
            row = await super().detail(ident)
            if self.wrong_owner:
                row["workspace_tags"][0]["value"] = "another-scope"
            return row

    cloud = DelayedDetailPG()
    profile = load_profile(auto_profile(tmp_path, monkeypatch))
    monkeypatch.setattr(
        "veadk.integrations.mpa.managed.pg_bootstrap.initialize_admin_database",
        AsyncMock(),
    )
    original_sleep = asyncio.sleep

    async def instant_sleep(_):
        await original_sleep(0)

    monkeypatch.setattr(
        "veadk.integrations.mpa.managed.pg_bootstrap.asyncio.sleep", instant_sleep
    )
    await prepare_postgres(profile, cloud, "account")
    assert cloud.reads == {"ws-1": 2, "ws-2": 2}

    cloud.wrong_owner = True
    with pytest.raises(DeploymentError, match="ownership tags differ"):
        await prepare_postgres(profile, cloud, "account")
    assert cloud.created == 2


@pytest.mark.asyncio
async def test_auto_reuses_two_workspaces_and_keeps_secrets_off_disk(
    tmp_path, monkeypatch
):
    from veadk.integrations.mpa.managed.pg_bootstrap import prepare_postgres

    profile = load_profile(auto_profile(tmp_path, monkeypatch))
    cloud = FakePG()
    init = AsyncMock()
    monkeypatch.setattr(
        "veadk.integrations.mpa.managed.pg_bootstrap.initialize_admin_database", init
    )
    first, second = await asyncio.gather(
        *[prepare_postgres(profile, cloud, "account") for _ in range(2)]
    )
    assert cloud.created == 2
    assert first.admin_url == second.admin_url
    assert first.managed.postgres.admin_workspace_id == "ws-1"
    assert first.managed.postgres.business_workspace_id == "ws-2"
    assert first.shared_url.endswith("/mpa_admin_db?sslmode=require")
    assert first.managed.runtime.env["PGHOST"] == "ws-2.example"
    assert b"fake" not in (tmp_path / "bootstrap.sqlite3").read_bytes()
    assert (tmp_path / "bootstrap.sqlite3").stat().st_mode & 0o777 == 0o600
    assert init.await_count == 2


@pytest.mark.asyncio
async def test_uncertain_create_does_not_create_again(tmp_path, monkeypatch):
    from veadk.integrations.mpa.managed.pg_bootstrap import prepare_postgres
    from veadk.integrations.mpa.managed.database import DeploymentError

    profile = load_profile(auto_profile(tmp_path, monkeypatch))
    cloud = FakePG()
    cloud.fail = True
    with pytest.raises(DeploymentError):
        await prepare_postgres(profile, cloud, "account")
    cloud.fail = False
    with pytest.raises(DeploymentError, match="uncertain"):
        await prepare_postgres(profile, cloud, "account")
    assert cloud.created == 1


@pytest.mark.asyncio
async def test_legacy_registry_prevents_empty_cutover(tmp_path, monkeypatch):
    from veadk.integrations.mpa.managed.pg_bootstrap import prepare_postgres
    from veadk.integrations.mpa.managed.database import DeploymentError
    from dataclasses import replace

    profile = replace(
        load_profile(auto_profile(tmp_path, monkeypatch)),
        shared_url="postgresql://u:p@old.example/registry",
    )
    cloud = FakePG()
    with pytest.raises(DeploymentError, match="migrat"):
        await prepare_postgres(profile, cloud, "account")
    assert cloud.created == 0


def test_connection_parameters_preserve_special_passwords():
    from veadk.integrations.mpa.managed.pg_cloud import parse_connection
    from sqlalchemy.engine import make_url

    result = parse_connection(
        {
            "connection_examples": [
                {
                    "connection_type": "Parameters",
                    "connection_example": "PGHOST='ws.example'\nPGPORT=5432\nPGDATABASE=aidb\nPGUSER=user_admin\nPGPASSWORD='a#b:@=x'\nPGSSLMODE=require",
                }
            ]
        }
    )
    assert make_url(result).password == "a#b:@=x"
    assert make_url(result).query["sslmode"] == "require"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field,value",
    [
        ("account_id", "other"),
        ("region_id", "cn-shanghai"),
        ("project_name", "other"),
        ("engine_version", "PostgreSQL_16"),
    ],
)
async def test_discovery_rejects_foreign_workspace(tmp_path, monkeypatch, field, value):
    from veadk.integrations.mpa.managed.pg_bootstrap import prepare_postgres
    from veadk.integrations.mpa.managed.database import DeploymentError

    profile = load_profile(auto_profile(tmp_path, monkeypatch))
    cloud = FakePG()
    cloud.rows["existing"] = workspace("mpa_admin_workspace", "existing")
    cloud.rows["existing"][field] = value
    with pytest.raises(DeploymentError, match="scope or engine"):
        await prepare_postgres(profile, cloud, "account")
    assert cloud.created == 0


@pytest.mark.asyncio
async def test_cancellation_recovers_recorded_workspace_without_recreating(
    tmp_path, monkeypatch
):
    from veadk.integrations.mpa.managed.pg_bootstrap import prepare_postgres
    from veadk.integrations.mpa.managed.database import DeploymentError

    profile = load_profile(auto_profile(tmp_path, monkeypatch))
    cloud = FakePG()
    original = cloud.connection
    entered = asyncio.Event()

    async def hanging(ident):
        entered.set()
        await asyncio.Future()

    monkeypatch.setattr(cloud, "connection", hanging)
    task = asyncio.create_task(prepare_postgres(profile, cloud, "account"))
    await asyncio.wait_for(entered.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cloud.created == 1
    cloud.connection = original
    monkeypatch.setattr(
        "veadk.integrations.mpa.managed.pg_bootstrap.initialize_admin_database",
        AsyncMock(),
    )
    await prepare_postgres(profile, cloud, "account")
    assert cloud.created == 2
    del cloud.rows["ws-1"]
    with pytest.raises(DeploymentError):
        await prepare_postgres(profile, cloud, "account")
    assert cloud.created == 2


@pytest.mark.asyncio
async def test_lost_create_response_discovers_tagged_workspace(tmp_path, monkeypatch):
    from veadk.integrations.mpa.managed.pg_bootstrap import prepare_postgres
    from veadk.integrations.mpa.managed.database import DeploymentError

    profile = load_profile(auto_profile(tmp_path, monkeypatch))
    cloud = FakePG()
    create = cloud.create

    async def lost(*args):
        await create(*args)
        raise TimeoutError()

    monkeypatch.setattr(cloud, "create", lost)
    with pytest.raises(DeploymentError, match="uncertain"):
        await prepare_postgres(profile, cloud, "account")
    cloud.create = create
    monkeypatch.setattr(
        "veadk.integrations.mpa.managed.pg_bootstrap.initialize_admin_database",
        AsyncMock(),
    )
    await prepare_postgres(profile, cloud, "account")
    assert cloud.created == 2


@pytest.mark.asyncio
async def test_explicit_adoption_and_migration_preserve_business_target(
    tmp_path, monkeypatch
):
    from dataclasses import replace
    from veadk.integrations.mpa.managed.pg_bootstrap import prepare_postgres
    from veadk.integrations.mpa.managed.database import DeploymentError

    profile = load_profile(auto_profile(tmp_path, monkeypatch))
    settings = profile.managed.postgres
    assert settings is not None
    settings.admin_workspace_id, settings.business_workspace_id = (
        "existing-admin",
        "existing-business",
    )
    cloud = FakePG()
    cloud.rows = {
        ident: workspace(name, ident)
        for name, ident in [
            ("mpa_admin_workspace", "existing-admin"),
            ("mpa_business_workspace", "existing-business"),
        ]
    }
    init = AsyncMock()
    monkeypatch.setattr(
        "veadk.integrations.mpa.managed.pg_bootstrap.initialize_admin_database", init
    )
    profile = replace(
        profile,
        admin_url="postgresql://user:fake@existing-business.example/aidb",
        shared_url="postgresql://user:fake@existing-business.example/registry",
    )
    resolved = await prepare_postgres(
        profile, cloud, "account", source_url=profile.shared_url
    )
    assert init.call_args.kwargs["source_url"] == profile.shared_url
    assert "existing-business.example" in resolved.admin_url
    assert cloud.created == 0
    settings.business_workspace_id = "different"
    with pytest.raises(DeploymentError, match="recorded bootstrap"):
        await prepare_postgres(profile, cloud, "account", source_url=profile.shared_url)


@pytest.mark.asyncio
async def test_sdk_uses_refreshed_sts_and_disables_create_retry(monkeypatch):
    from types import SimpleNamespace
    from veadk.integrations.mpa.managed.pg_cloud import PGCloud
    import volcenginesdkaidap as sdk

    tokens = []
    requests = []

    def credentials():
        token = f"temporary-{len(tokens)}"
        tokens.append(token)
        return SimpleNamespace(
            access_key_id="fake-ak", secret_access_key="fake-sk", session_token=token
        )

    class Client:
        def __init__(self, client):
            assert client.configuration.auto_retry is False
            assert client.configuration.session_token == tokens[-1]
            assert client.configuration.region == "cn-beijing"

        def create_workspace(self, request, **kw):
            assert kw["_request_timeout"] == 30
            requests.append(request.to_dict())
            return sdk.CreateWorkspaceResponse(workspace_id="ws-created")

    monkeypatch.setattr(sdk, "AIDAPApi", Client)
    cloud = PGCloud(region="cn-beijing", credentials=credentials)
    for _ in range(2):
        assert (
            await cloud.create(
                "mpa_admin_workspace", "default", {"veadk-pg-purpose": "admin"}
            )
            == "ws-created"
        )
    assert len(set(tokens)) == 2
    assert requests[0]["engine_version"] == "PostgreSQL_17"
    assert requests[0]["workspace_tags"] == [
        {"key": "veadk-pg-purpose", "value": "admin"}
    ]


@pytest.mark.asyncio
async def test_sdk_create_workspace_failure_does_not_retry(monkeypatch):
    from types import SimpleNamespace
    from veadk.integrations.mpa.managed.pg_cloud import PGCloud, PGCloudError
    import volcenginesdkaidap as sdk

    calls = 0

    def credentials():
        return SimpleNamespace(
            access_key_id="fake-ak", secret_access_key="fake-sk", session_token=""
        )

    class Client:
        def __init__(self, client):
            pass

        def create_workspace(self, request, **kw):
            nonlocal calls
            calls += 1
            raise RuntimeError("private transport failure")

    monkeypatch.setattr(sdk, "AIDAPApi", Client)
    cloud = PGCloud(region="cn-beijing", credentials=credentials)
    with pytest.raises(PGCloudError, match="CloudRequestFailed"):
        await cloud.create(
            "mpa_admin_workspace", "default", {"veadk-pg-purpose": "admin"}
        )
    assert calls == 1


@pytest.mark.asyncio
async def test_sdk_connection_and_pagination_contract(monkeypatch):
    from veadk.integrations.mpa.managed.pg_cloud import PGCloud

    cloud = PGCloud(region="cn-beijing", credentials=lambda: None)
    results = {
        "describe_branches": {
            "branches": [
                {
                    "branch_id": "branch",
                    "branch_name": "main",
                    "branch_status": "Running",
                }
            ]
        },
        "describe_computes": {
            "computes": [{"compute_id": "compute", "compute_status": "Running"}]
        },
        "describe_workspace_endpoint": {
            "endpoints": [
                {"addresses": [{"address_type": "Public", "address_id": "address"}]}
            ]
        },
        "describe_db_accounts": {"accounts": [{"account_name": "user_admin"}]},
        "describe_databases": {"databases": [{"database_name": "aidb"}]},
        "describe_db_account_connection": {
            "connection_examples": [
                {
                    "connection_type": "Parameters",
                    "connection_example": "PGHOST=db.example\nPGUSER=user_admin\nPGPASSWORD=fake\nPGDATABASE=aidb",
                }
            ]
        },
    }

    async def call(method, request, **params):
        import volcenginesdkaidap as sdk

        getattr(sdk, request)(**params)
        if method == "describe_db_account_connection":
            assert params == dict(
                workspace_id="ws",
                branch_id="branch",
                compute_id="compute",
                address_id="address",
                account_name="user_admin",
                database_name="aidb",
            )
        return results[method]

    monkeypatch.setattr(cloud, "call", call)
    assert "db.example" in await cloud.connection("ws")
    calls = []

    async def pages(method, request, **params):
        calls.append(params["offset"])
        if not params["offset"]:
            return {
                "workspaces": [workspace(f"other-{n}", f"ws-{n}") for n in range(100)]
            }
        return {"workspaces": [workspace("mpa_admin_workspace", "ws-target")]}

    monkeypatch.setattr(cloud, "call", pages)
    assert (await cloud.find("default", "mpa_admin_workspace"))[0][
        "workspace_id"
    ] == "ws-target"
    assert calls == [0, 100]


@pytest.mark.asyncio
async def test_sdk_read_calls_retry_transient_failures(monkeypatch):
    from types import SimpleNamespace
    from veadk.integrations.mpa.managed.diagnostics import diagnostic_scope
    from veadk.integrations.mpa.managed.pg_cloud import PGCloud
    import volcenginesdkaidap as sdk

    calls = []

    def credentials():
        return SimpleNamespace(
            access_key_id="fake-ak", secret_access_key="fake-sk", session_token=""
        )

    class TransientError(RuntimeError):
        body = json.dumps(
            {
                "ResponseMetadata": {
                    "RequestId": "0123456789ABCDEF",
                    "Error": {"Code": "InternalError", "Message": "private"},
                }
            }
        )

    class Client:
        def __init__(self, client):
            pass

        def describe_branches(self, request, **kw):
            calls.append("describe_branches")
            if len(calls) < 3:
                raise TransientError("private")
            return SimpleNamespace(
                to_dict=lambda: {
                    "branches": [
                        {
                            "branch_id": "branch",
                            "branch_name": "main",
                            "branch_status": "Running",
                        }
                    ]
                }
            )

        def describe_computes(self, request, **kw):
            return SimpleNamespace(
                to_dict=lambda: {
                    "computes": [{"compute_id": "compute", "compute_status": "Running"}]
                }
            )

        def describe_workspace_endpoint(self, request, **kw):
            return SimpleNamespace(
                to_dict=lambda: {
                    "endpoints": [
                        {
                            "addresses": [
                                {"address_type": "Public", "address_id": "address"}
                            ]
                        }
                    ]
                }
            )

        def describe_db_accounts(self, request, **kw):
            return SimpleNamespace(
                to_dict=lambda: {"accounts": [{"account_name": "user_admin"}]}
            )

        def describe_databases(self, request, **kw):
            return SimpleNamespace(
                to_dict=lambda: {"databases": [{"database_name": "aidb"}]}
            )

        def describe_db_account_connection(self, request, **kw):
            return SimpleNamespace(
                to_dict=lambda: {
                    "connection_examples": [
                        {
                            "connection_type": "Parameters",
                            "connection_example": "PGHOST=db.example\nPGUSER=user_admin\nPGPASSWORD=fake\nPGDATABASE=aidb",
                        }
                    ]
                }
            )

    monkeypatch.setattr(sdk, "AIDAPApi", Client)
    monkeypatch.setattr(
        "veadk.integrations.mpa.managed.pg_cloud.asyncio.sleep", AsyncMock()
    )
    diagnostics = []
    with diagnostic_scope(diagnostics.append):
        assert "db.example" in await PGCloud(
            region="cn-beijing", credentials=credentials
        ).connection("ws")
    assert calls == ["describe_branches", "describe_branches", "describe_branches"]
    assert diagnostics[:2] == [
        {
            "operation": "aidap_describe_branches",
            "category": "unavailable",
            "attempt": 1,
            "outcome": "retrying",
            "errorCode": "InternalError",
            "requestId": "0123456789ABCDEF",
        },
        {
            "operation": "aidap_describe_branches",
            "category": "unavailable",
            "attempt": 2,
            "outcome": "retrying",
            "errorCode": "InternalError",
            "requestId": "0123456789ABCDEF",
        },
    ]


@pytest.mark.asyncio
async def test_sdk_read_calls_tolerate_repeated_cross_region_failures(monkeypatch):
    from types import SimpleNamespace
    from veadk.integrations.mpa.managed.diagnostics import diagnostic_scope
    from veadk.integrations.mpa.managed.pg_cloud import PGCloud
    import volcenginesdkaidap as sdk

    calls = []

    def credentials():
        return SimpleNamespace(
            access_key_id="fake-ak", secret_access_key="fake-sk", session_token=""
        )

    class TransientError(RuntimeError):
        body = json.dumps(
            {
                "ResponseMetadata": {
                    "RequestId": "0123456789ABCDEF",
                    "Error": {"Code": "CloudRequestFailed", "Message": "private"},
                }
            }
        )

    class Client:
        def __init__(self, client):
            pass

        def describe_db_accounts(self, request, **kw):
            calls.append("describe_db_accounts")
            if len(calls) < 6:
                raise TransientError("private")
            return SimpleNamespace(
                to_dict=lambda: {"accounts": [{"account_name": "user_admin"}]}
            )

    monkeypatch.setattr(sdk, "AIDAPApi", Client)
    sleep = AsyncMock()
    monkeypatch.setattr("veadk.integrations.mpa.managed.pg_cloud.asyncio.sleep", sleep)
    diagnostics = []
    with diagnostic_scope(diagnostics.append):
        assert await PGCloud(region="cn-beijing", credentials=credentials).listing(
            "describe_db_accounts",
            "DescribeDBAccountsRequest",
            "accounts",
            workspace_id="ws",
            branch_id="branch",
        ) == [{"account_name": "user_admin"}]
    assert calls == ["describe_db_accounts"] * 6
    assert [call.args[0] for call in sleep.call_args_list] == [1, 2, 4, 8, 16]
    assert [item["attempt"] for item in diagnostics] == [1, 2, 3, 4, 5]
    assert all(item["outcome"] == "retrying" for item in diagnostics)


@pytest.mark.asyncio
async def test_provider_errors_do_not_expose_response_secrets(monkeypatch):
    from veadk.integrations.mpa.managed.pg_cloud import PGCloud
    from veadk.integrations.mpa.managed.database import DeploymentError

    def fail():
        raise ValueError("secret-value")

    monkeypatch.setattr(
        "veadk.integrations.mpa.managed.pg_cloud.asyncio.sleep", AsyncMock()
    )
    with pytest.raises(DeploymentError) as error:
        await PGCloud(region="cn-beijing", credentials=fail).detail("ws")
    assert "secret-value" not in str(error.value)


@pytest.mark.parametrize("state", ["Failed", "Deleted", "Deleting", "unknown", ""])
def test_unknown_and_failed_states_fail_closed(state):
    from veadk.integrations.mpa.managed.pg_cloud import check_ready
    from veadk.integrations.mpa.managed.database import DeploymentError

    with pytest.raises(DeploymentError):
        check_ready(state)


@pytest.mark.asyncio
async def test_definite_permission_rejection_can_retry_after_permission_fix(
    tmp_path, monkeypatch
):
    from veadk.integrations.mpa.managed.pg_bootstrap import prepare_postgres
    from veadk.integrations.mpa.managed.pg_cloud import PGCloudError

    profile = load_profile(auto_profile(tmp_path, monkeypatch))
    cloud = FakePG()
    create = cloud.create
    cloud.create = AsyncMock(
        side_effect=PGCloudError("create_workspace", "AccessDenied")
    )
    with pytest.raises(PGCloudError, match="AccessDenied"):
        await prepare_postgres(profile, cloud, "account")
    cloud.create = create
    monkeypatch.setattr(
        "veadk.integrations.mpa.managed.pg_bootstrap.initialize_admin_database",
        AsyncMock(),
    )
    await prepare_postgres(profile, cloud, "account")
    assert cloud.created == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["flat", "template", "reference"])
async def test_provision_resolves_pg_before_template_and_overrides_inherited_credentials(
    tmp_path, monkeypatch, source
):
    from types import SimpleNamespace
    from veadk.integrations.mpa.managed import service, pg_bootstrap, pg_cloud
    from tests.integrations.mpa_managed.test_agent_deployment import template

    profile = load_profile(auto_profile(tmp_path, monkeypatch))
    old = template()
    old["Envs"] += [
        {"Key": "PGHOST", "Value": "old.example"},
        {"Key": "PGPASSWORD", "Value": "old-password"},
    ]
    if source == "flat":
        profile.managed.from_runtime = ""
        profile.values.update(
            image="registry/image:v1",
            model_provider="openai",
            model_api_base="https://model.example",
            model_api_key="fake",
            model_name="model",
        )
    elif source == "template":
        profile.managed.from_runtime = ""
        profile.template = old
    else:
        profile.managed.from_runtime = "r-source"
    cloud = SimpleNamespace(
        account_id=AsyncMock(return_value="account"),
        _credentials=lambda: None,
        get=AsyncMock(return_value=old),
    )
    monkeypatch.setattr(service, "RuntimeCloud", lambda **kw: cloud)
    monkeypatch.setattr(
        service,
        "ensure_workload_identity",
        AsyncMock(
            return_value=SimpleNamespace(
                workload_pool_name="agentkit-studio-workload",
                workload_identity_name="mi-123456789abc-studio",
            )
        ),
    )
    monkeypatch.setattr(pg_cloud, "PGCloud", lambda **kw: FakePG())
    monkeypatch.setattr(pg_bootstrap, "initialize_admin_database", AsyncMock())

    class Verified(Exception):
        pass

    def check(*, admin_url, runtime_env):
        assert runtime_env["PGHOST"] == "ws-2.example"
        assert runtime_env["PGPASSWORD"] == "fake"
        assert "ws-2.example" in admin_url
        raise Verified()

    monkeypatch.setattr(service, "AgentDatabaseProvisioner", check)
    stages = []
    with pytest.raises(Verified):
        await service.provision(
            profile, agent_id="mi-123456789abc", owner="owner", progress=stages.append
        )
    assert stages == [
        "checking",
        "admin_workspace",
        "business_workspace",
        "admin_database",
    ]


def test_config_route_auto_does_not_call_cloud_or_return_credentials(
    tmp_path, monkeypatch
):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from frontend.server import mpa_creation
    from veadk.integrations.mpa.managed.pg_cloud import PGCloud

    monkeypatch.setenv("VEADK_MPA_CONFIG_MODEL_AGENT_API_KEY", "test-model-key")
    monkeypatch.setattr(mpa_creation, "load_volcengine_credentials", lambda *_: None)
    start = AsyncMock(return_value={"id": "task"})
    from veadk.integrations.mpa.managed.tasks import CreationTasks

    tasks = CreationTasks(tmp_path / "tasks.sqlite3")
    monkeypatch.setattr(tasks, "start", start)
    app = FastAPI()
    mpa_creation.mount_mpa_creation_routes(
        app,
        owner=lambda request: "user",
        service=tasks,
    )
    cloud = AsyncMock(side_effect=AssertionError("No cloud calls on config inspection"))
    monkeypatch.setattr(PGCloud, "call", cloud)
    with TestClient(app) as client:
        response = client.get("/web/mpa-creation/config?region=cn-beijing")
        assert response.json()["postgresMode"] == "auto"
        assert "postgresql://" not in response.text
        payload = dict(
            requestId="11111111-1111-4111-8111-111111111111",
            agentId="mi-test",
            region="cn-beijing",
        )
        assert (
            client.post(
                "/web/mpa-creation/tasks",
                json={**payload, "pgHost": "old.example", "pgPort": "5432"},
            ).status_code
            == 400
        )
        assert client.post("/web/mpa-creation/tasks", json=payload).status_code == 202
        assert "pgHost" not in start.call_args.args[1]
    cloud.assert_not_awaited()


@pytest.mark.asyncio
async def test_bootstrap_deadline_preserves_identity_for_retry(tmp_path, monkeypatch):
    from veadk.integrations.mpa.managed.pg_bootstrap import prepare_postgres
    from veadk.integrations.mpa.managed.database import DeploymentError

    profile = load_profile(auto_profile(tmp_path, monkeypatch))
    assert profile.managed.postgres is not None
    profile.managed.postgres = profile.managed.postgres.model_copy(
        update={"timeout_seconds": 0.02}
    )
    cloud = FakePG()
    original = cloud.connection

    async def pending(ident):
        await asyncio.Future()

    monkeypatch.setattr(cloud, "connection", pending)
    with pytest.raises(DeploymentError, match="timed out"):
        await prepare_postgres(profile, cloud, "account")
    cloud.connection = original
    profile.managed.postgres = profile.managed.postgres.model_copy(
        update={"timeout_seconds": 30}
    )
    monkeypatch.setattr(
        "veadk.integrations.mpa.managed.pg_bootstrap.initialize_admin_database",
        AsyncMock(),
    )
    await prepare_postgres(profile, cloud, "account")
    assert cloud.created == 2


def test_admin_init_cli_uses_sts_auto_bootstrap_without_printing_connections(
    tmp_path, monkeypatch
):
    from click.testing import CliRunner
    from veadk.cli.cli_mpa_admin import init_admin_db
    from veadk.integrations.mpa.managed import runtime, pg_cloud, pg_bootstrap
    from types import SimpleNamespace

    path = auto_profile(tmp_path, monkeypatch)
    cloud = SimpleNamespace(
        account_id=AsyncMock(return_value="account"), _credentials=lambda: None
    )
    monkeypatch.setattr(runtime, "RuntimeCloud", lambda **kw: cloud)
    monkeypatch.setattr(pg_cloud, "PGCloud", lambda **kw: FakePG())
    init = AsyncMock()
    monkeypatch.setattr(pg_bootstrap, "initialize_admin_database", init)
    result = CliRunner().invoke(init_admin_db, ["--config", str(path)])
    assert result.exit_code == 0, result.output
    assert "mpa_admin_db" in result.output
    assert "postgresql" not in result.output and "fake" not in result.output
    assert init.await_count == 1


@pytest.mark.asyncio
async def test_ambiguous_name_is_never_adopted(tmp_path, monkeypatch):
    from veadk.integrations.mpa.managed.pg_bootstrap import prepare_postgres
    from veadk.integrations.mpa.managed.database import DeploymentError

    profile = load_profile(auto_profile(tmp_path, monkeypatch))
    cloud = FakePG()
    cloud.rows = {
        ident: workspace("mpa_admin_workspace", ident) for ident in ("first", "second")
    }
    with pytest.raises(DeploymentError, match="Multiple"):
        await prepare_postgres(profile, cloud, "account")
    assert cloud.created == 0


@pytest.mark.asyncio
async def test_invalid_explicit_adoption_does_not_pin_foreign_identity(
    tmp_path, monkeypatch
):
    from veadk.integrations.mpa.managed.pg_bootstrap import prepare_postgres
    from veadk.integrations.mpa.managed.database import DeploymentError

    profile = load_profile(auto_profile(tmp_path, monkeypatch))
    settings = profile.managed.postgres
    assert settings is not None
    settings.admin_workspace_id = "foreign"
    cloud = FakePG()
    cloud.rows["foreign"] = workspace("mpa_admin_workspace", "foreign")
    cloud.rows["foreign"]["account_id"] = "other"
    with pytest.raises(DeploymentError):
        await prepare_postgres(profile, cloud, "account")
    cloud.rows["correct"] = workspace("mpa_admin_workspace", "correct")
    settings.admin_workspace_id = "correct"
    monkeypatch.setattr(
        "veadk.integrations.mpa.managed.pg_bootstrap.initialize_admin_database",
        AsyncMock(),
    )
    resolved = await prepare_postgres(profile, cloud, "account")
    assert resolved.managed.postgres.admin_workspace_id == "correct"


def test_existing_registry_requires_migration_before_auto_is_ready(
    tmp_path, monkeypatch
):
    profile = load_profile(auto_profile(tmp_path, monkeypatch))
    from dataclasses import replace

    profile = replace(
        profile,
        shared_url="postgresql://owner:fake@legacy.example/registry",
    )
    summary = profile.summary()
    assert summary["postgresMode"] == "auto"
    assert summary["pgHost"] == ""
    assert summary["configured"] is False
    assert summary["postgresMigrationRequired"] is True
    assert "fake" not in str(summary)


def test_auto_mode_can_explicitly_ignore_legacy_pg_urls(tmp_path, monkeypatch):
    path = auto_profile(tmp_path, monkeypatch)
    data = yaml.safe_load(path.read_text())
    data["managed"]["postgres"]["legacy-urls"] = "ignore"
    path.write_text(yaml.safe_dump(data))
    monkeypatch.setenv(
        "DEPLOYMENT_DATABASE_ADMIN_URL", "postgresql://owner:fake@legacy.example/aidb"
    )
    monkeypatch.setenv(
        "SHARED_APIG_DATABASE_URL", "postgresql://owner:fake@legacy.example/registry"
    )

    profile = load_profile(path)
    assert profile.admin_url == profile.shared_url == ""
    assert profile.summary()["configured"] is True
    assert "postgresMigrationRequired" not in profile.summary()
    assert with_creation_resources(profile, {}).shared_url == ""
