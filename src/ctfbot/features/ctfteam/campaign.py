import datetime
import time

from ctfbot.db import Database
from ctfbot.errors import ServiceError
from ctfbot.features.ctfteam.models import Campaign, CampaignDraft

MAX_ACTIVE_PER_USER = 5
MAX_CTF_NAME_LENGTH = 60
ARCHIVE_DELAY_DAYS = 30
INPUT_DATETIME_FORMAT = "%Y-%m-%d %H:%M"


def parse_datetime(raw: str, tz: datetime.tzinfo) -> datetime.datetime:
    # Nonexistent or repeated DST wall times are deliberately not rejected; they
    # resolve with ZoneInfo's default fold=0.
    try:
        return datetime.datetime.strptime(raw.strip(), INPUT_DATETIME_FORMAT).replace(
            tzinfo=tz
        )
    except ValueError as exc:
        raise ServiceError(
            "開始/終了日時の形式が不正です。YYYY-MM-DD HH:MM 形式で入力してください。"
        ) from exc


def now_unix() -> int:
    return int(time.time())


def parse_campaign_draft(
    *,
    ctf_name: str,
    start_at_raw: str,
    end_at_raw: str,
    timezone: datetime.tzinfo,
) -> CampaignDraft:
    normalized_name = " ".join(ctf_name.strip().split())
    if not normalized_name:
        raise ServiceError("CTF名を入力してください。")
    if len(normalized_name) > MAX_CTF_NAME_LENGTH:
        raise ServiceError(
            f"CTF名が長すぎます。{MAX_CTF_NAME_LENGTH}文字以内で入力してください。"
        )

    start_at = parse_datetime(start_at_raw, timezone)
    end_at_unix = None
    if end_at_raw.strip():
        end_at = parse_datetime(end_at_raw, timezone)
        if end_at <= start_at:
            raise ServiceError(
                "終了日時は開始日時より後にしてください。"
                "常設CTFの場合は終了日時を空欄にしてください。"
            )
        end_at_unix = int(end_at.timestamp())

    return CampaignDraft(
        ctf_name=normalized_name,
        start_at_unix=int(start_at.timestamp()),
        end_at_unix=end_at_unix,
    )


def ensure_campaign_can_be_created(
    db: Database,
    *,
    created_by: int,
    draft: CampaignDraft,
) -> None:
    if db.count_active_campaigns_by_creator(created_by) >= MAX_ACTIVE_PER_USER:
        raise ServiceError(
            "同時に作成できる active 募集数の上限に達しています。"
            f"(上限: {MAX_ACTIVE_PER_USER})"
        )
    if db.has_active_campaign_with_name(draft.ctf_name):
        raise ServiceError(
            "同名の active 募集が既に存在します。"
            "別名を使うか既存募集を close してください。"
        )


def calculate_close() -> tuple[int, int]:
    closed_at = now_unix()
    archive_at = closed_at + ARCHIVE_DELAY_DAYS * 24 * 60 * 60
    return closed_at, archive_at


def is_expired(campaign: Campaign) -> bool:
    return campaign.end_at_unix is not None and campaign.end_at_unix <= now_unix()


def is_started(campaign: Campaign) -> bool:
    return campaign.start_at_unix <= now_unix()
