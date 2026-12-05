"""トリガーワード type (TRIGGER_TAG_TYPE_NAME) の見直し除外テスト (LoRAIro #1747)。

LoRA のトリガーワードは Danbooru 系の DB に無い造語なので、評価 format (danbooru) に
status が無く type も unknown になる。ユーザー DB で type を ``trigger`` に付け替えた
タグだけ ``missing_format_status`` / ``unknown_type`` を付けないことを、実際の
overlay 書き込み (``update_tags_type_batch``) を通して確かめる。
"""

from __future__ import annotations

from collections.abc import Callable

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from genai_tag_db_tools import TRIGGER_TAG_TYPE_NAME, is_trigger_tag
from genai_tag_db_tools.core_api import recommend_manual_refinement, recommend_tag_record_refinement
from genai_tag_db_tools.db.overlay_reader import OverlayTagReader
from genai_tag_db_tools.db.repository import MergedTagReader, TagReader, TagRepository
from genai_tag_db_tools.db.schema import (
    USER_TAG_ID_OFFSET,
    Base,
    Tag,
    TagFormat,
    TagStatus,
    TagTypeFormatMapping,
    TagTypeName,
    UserOverlayBase,
    UserTag,
    UserTagStatusPatch,
)
from genai_tag_db_tools.models import TagTypeUpdate

pytestmark = pytest.mark.db_tools

_DANBOORU_ID = 1
_LORAIRO_ID = 1000
_GIRL_ID = 100
_FSOTOGI_ID = USER_TAG_ID_OFFSET + 1
_OTOGI1_ID = USER_TAG_ID_OFFSET + 2
_KNOWN_TYPE_NAMES = {
    "lore",
    "contributor",
    "content-fanmade",
    "origin",
    "species",
    "spoiler",
    "invalid",
    "organization",
    "oc",
    "error",
    "copyright",
    "unknown",
    "body-type",
    "general",
    "meta",
    "artist",
    "deprecated",
    "rating",
    "content-official",
    "character",
}


def _memory_session_factory(*, overlay: bool = False) -> Callable[[], Session]:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    if overlay:
        UserOverlayBase.metadata.create_all(engine)
    return sessionmaker(bind=engine, autoflush=False, autocommit=False)


@pytest.fixture()
def trigger_env() -> tuple[MergedTagReader, TagRepository]:
    """danbooru の base DB と、Lorairo format に unknown で入った造語 2 件を持つユーザー DB。"""
    base_factory = _memory_session_factory()
    user_factory = _memory_session_factory(overlay=True)
    with base_factory() as session:
        session.add(TagFormat(format_id=_DANBOORU_ID, format_name="danbooru"))
        session.add(TagTypeName(type_name_id=1, type_name="general"))
        session.add(TagTypeFormatMapping(format_id=_DANBOORU_ID, type_id=0, type_name_id=1))
        session.add(Tag(tag_id=_GIRL_ID, source_tag="1girl", tag="1girl"))
        session.add(
            TagStatus(
                tag_id=_GIRL_ID, format_id=_DANBOORU_ID, type_id=0, alias=False, preferred_tag_id=_GIRL_ID
            )
        )
        session.commit()
    with user_factory() as session:
        session.add(TagFormat(format_id=_LORAIRO_ID, format_name="Lorairo"))
        session.add(TagTypeName(type_name_id=1, type_name="unknown"))
        session.add(TagTypeFormatMapping(format_id=_LORAIRO_ID, type_id=0, type_name_id=1))
        session.add(UserTag(tag_id=_FSOTOGI_ID, source_tag="fsotogi", tag="fsotogi"))
        session.add(UserTag(tag_id=_OTOGI1_ID, source_tag="otogi1", tag="otogi1"))
        session.flush()
        for tag_id in (_FSOTOGI_ID, _OTOGI1_ID):
            session.add(
                UserTagStatusPatch(
                    target_scope="user",
                    target_tag_id=tag_id,
                    format_id=_LORAIRO_ID,
                    type_id=0,
                    alias=False,
                    preferred_scope="user",
                    preferred_tag_id=tag_id,
                    deprecated=False,
                )
            )
        session.commit()
    merged = MergedTagReader(base_repo=TagReader(base_factory), user_repo=OverlayTagReader(user_factory))
    return merged, TagRepository(user_factory, reader=merged)


def _codes(recommendation) -> list[str]:
    return [reason.code for reason in recommendation.reasons]


def _record_row(merged: MergedTagReader, tag: str):
    rows = merged.search_tags(tag, partial=False, resolve_preferred=False)
    assert len(rows) == 1
    return rows[0]


def test_trigger_type_name_does_not_collide_with_existing_type_names() -> None:
    assert TRIGGER_TAG_TYPE_NAME not in _KNOWN_TYPE_NAMES


def test_unregistered_coined_tag_still_needs_review(trigger_env) -> None:
    merged, _repo = trigger_env

    assert is_trigger_tag(merged, _FSOTOGI_ID) is False
    assert _codes(recommend_manual_refinement("fsotogi", merged)) == ["missing_format_status"]
    record = recommend_tag_record_refinement(
        _record_row(merged, "fsotogi"), format_name="unknown", repo=merged
    )
    assert "missing_format_status" in _codes(record)


def test_trigger_type_suppresses_missing_status_and_unknown_type(trigger_env) -> None:
    merged, repo = trigger_env

    repo.update_tags_type_batch(
        [TagTypeUpdate(tag_id=_FSOTOGI_ID, type_name=TRIGGER_TAG_TYPE_NAME)], format_id=_LORAIRO_ID
    )

    assert is_trigger_tag(merged, _FSOTOGI_ID) is True
    manual = recommend_manual_refinement("fsotogi", merged)
    assert manual.needs_refinement is False
    assert manual.reasons == []

    row = _record_row(merged, "fsotogi")
    # danbooru 評価でも Lorairo format の type patch が row に反映されている (#1747 未検証点)。
    assert row["format_statuses"]["Lorairo"]["type_name"] == TRIGGER_TAG_TYPE_NAME
    for format_name in ("unknown", "danbooru", "Lorairo"):
        record = recommend_tag_record_refinement(row, format_name=format_name, repo=merged)
        assert "missing_format_status" not in _codes(record)
        assert "unknown_type" not in _codes(record)

    # 登録していない造語は従来どおり見直し対象のまま。
    assert is_trigger_tag(merged, _OTOGI1_ID) is False
    assert _codes(recommend_manual_refinement("otogi1", merged)) == ["missing_format_status"]


def test_reverting_trigger_type_to_unknown_restores_review(trigger_env) -> None:
    merged, repo = trigger_env
    repo.update_tags_type_batch(
        [TagTypeUpdate(tag_id=_FSOTOGI_ID, type_name=TRIGGER_TAG_TYPE_NAME)], format_id=_LORAIRO_ID
    )

    repo.update_tags_type_batch(
        [TagTypeUpdate(tag_id=_FSOTOGI_ID, type_name="unknown")], format_id=_LORAIRO_ID
    )

    assert is_trigger_tag(merged, _FSOTOGI_ID) is False
    assert _codes(recommend_manual_refinement("fsotogi", merged)) == ["missing_format_status"]
    record = recommend_tag_record_refinement(
        _record_row(merged, "fsotogi"), format_name="Lorairo", repo=merged
    )
    assert "unknown_type" in _codes(record)


def test_known_tag_is_not_trigger(trigger_env) -> None:
    merged, _repo = trigger_env

    assert is_trigger_tag(merged, _GIRL_ID) is False
    assert recommend_manual_refinement("1girl", merged).needs_refinement is False


def test_is_trigger_tag_without_repo_is_false() -> None:
    assert is_trigger_tag(None, _FSOTOGI_ID) is False
