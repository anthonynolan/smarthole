"""smarthole: hosted Anki reviewer with FSRS scheduling on MongoDB Atlas."""

import hashlib
import json
import logging
import mimetypes
import os
import re
import shutil
import tempfile
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

from dotenv import load_dotenv
from fastapi import (
    Cookie,
    Depends,
    FastAPI,
    File,
    HTTPException,
    Query,
    UploadFile,
    status,
)
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    Response,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from mongoengine import Q
from mongoengine.connection import get_connection
from pydantic import BaseModel, EmailStr

load_dotenv()

logger = logging.getLogger(__name__)

from . import ai_review, apkg_import, embeddings, fsrs_service, mongo_connection
from . import reminders as reminders_service
from .auth import (
    SESSION_COOKIE,
    SESSION_DAYS,
    create_session,
    destroy_session,
    get_current_user,
    get_google_client_id,
    hash_password,
    verify_google_token,
    verify_password,
)
from .metrics import CARDS_CREATED, CARDS_UPDATED
from .models import Card, CardState, Deck, Feedback, Media, Review, Session, User
from .models import ensure_card_number as _ensure_card_number
from .models import next_card_number as _next_card_number


def _admin_emails() -> set[str]:
    raw = os.getenv("ADMIN_EMAILS", "anthonynolan@gmail.com")
    return {e.strip().lower() for e in raw.split(",") if e.strip()}


def _require_admin(user: User) -> None:
    if (user.email or "").lower() not in _admin_emails():
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Admin only")


def _feedback_row(f: Feedback) -> dict:
    return {
        "id": str(f.id),
        "email": f.email,
        "username": f.username or "",
        "text": f.text,
        "screen": f.screen or "",
        "status": f.status,
        "created_at": f.created_at.isoformat() if f.created_at else None,
    }

STATIC_DIR = Path(__file__).parent / "static"
CLIENT_DIST = Path(__file__).resolve().parents[2] / "smarthole-client" / "dist"


class AuthBody(BaseModel):
    email: EmailStr
    password: str


class ReviewBody(BaseModel):
    rating: int


class CardBody(BaseModel):
    deck_id: str
    front: str
    back: str


class CardUpdateBody(BaseModel):
    front: str
    back: str


class DueBody(BaseModel):
    due: str


class AiReviewBody(BaseModel):
    mode: Literal["split", "custom"] = "split"
    question: str | None = None


class GenerateBody(BaseModel):
    deck_id: str
    content: str


class PreferencesBody(BaseModel):
    daily_goal: int | None = None
    reminder_enabled: bool | None = None


class DeckSettingsBody(BaseModel):
    new_cards_per_day: int | None = None
    new_order: str | None = None


class FsrsSettingsBody(BaseModel):
    learning_steps: list[int] | None = None
    relearning_steps: list[int] | None = None


class CardTagsBody(BaseModel):
    tags: list[str]


class BulkTagsBody(BaseModel):
    card_ids: list[str]
    add: list[str] | None = None
    remove: list[str] | None = None


MAX_TAGS_PER_CARD = 20
MAX_TAG_LENGTH = 50


def normalize_tags(values: list[str] | None) -> list[str]:
    """Lowercase, strip, dedupe; raise ValueError on too many/long tags."""
    cleaned = []
    for value in values or []:
        tag = (value or "").strip().lower()
        if tag and tag not in cleaned:
            cleaned.append(tag)
    if len(cleaned) > MAX_TAGS_PER_CARD:
        raise ValueError(f"At most {MAX_TAGS_PER_CARD} tags per card")
    for tag in cleaned:
        if len(tag) > MAX_TAG_LENGTH:
            raise ValueError(f'Tag "{tag}" exceeds {MAX_TAG_LENGTH} characters')
    return cleaned


class ChatHistoryMessage(BaseModel):
    role: Literal["user", "assistant"] = "user"
    text: str


class ChatBody(BaseModel):
    message: str
    deck_ids: list[str] | None = None
    history: list[ChatHistoryMessage] | None = None


CHAT_CONTEXT_CARDS = 8


class FeedbackBody(BaseModel):
    text: str
    screen: str | None = None


class FeedbackStatusBody(BaseModel):
    status: str


class OverwriteDevBody(BaseModel):
    confirm: str | None = None


FEEDBACK_STATUSES = ("submitted", "in_progress", "resolved")


class GoogleBody(BaseModel):
    token: str


def utcnow() -> datetime:
    return datetime.now(UTC)


# Process start (UTC): the honest proxy for "last server deploy/restart".
SERVER_STARTED_AT = utcnow()


def _related_min_score() -> float:
    try:
        return float(os.getenv("RELATED_MIN_SCORE", "0.7"))
    except ValueError:
        return 0.7


def find_related_cards(user: User, card: Card, limit: int = 3) -> list[dict]:
    """Cards most similar to ``card`` (similarity desc, above min score).

    Searches the user's own decks, excluding the card itself, deleted,
    and suspended cards. Raises when no query vector is available or
    Atlas/a vector index is missing — the endpoint degrades to
    ``unavailable``.
    """
    query_vector = list(card.embedding or [])
    if not query_vector:
        text = embeddings.card_embedding_text(card.front_html, card.back_html)
        query_vector, _ = embeddings.embed_text(text)
    deck_ids = [d.id for d in Deck.objects(owner=user)]
    rows = embeddings.similar_cards(
        Card._get_collection(),
        query_vector,
        exclude_id=card.id,
        deck_ids=deck_ids or None,
        limit=limit,
        min_score=_related_min_score(),
    )
    decks = {d.id: d for d in Deck.objects(id__in=[r["deck"] for r in rows])} if rows else {}
    out = []
    for r in rows:
        deck = decks.get(r["deck"])
        out.append(
            {
                "card_id": str(r["_id"]),
                "front_text": plain_text(r.get("front_html") or ""),
                "deck_name": deck.name if deck else "",
                "score": round(float(r.get("score") or 0), 4),
            }
        )
    return out


# MCP (Streamable HTTP) for external AI clients such as ChatGPT.
# Disable with MCP_ENABLED=0.
_MCP_ENABLED = os.getenv("MCP_ENABLED", "1") == "1"


class _McpDispatch:
    """Stable mount target forwarding to the current lifespan's MCP app.

    The MCP SDK allows a single session-manager run per server instance, so
    each ASGI lifespan gets a fresh sub-app (this also keeps repeated
    TestClient lifespans in the test suite working).
    """

    def __init__(self):
        self.current = None

    async def __call__(self, scope, receive, send):
        assert self.current is not None, "MCP app not initialized"
        await self.current(scope, receive, send)


_mcp_dispatch = _McpDispatch()


@asynccontextmanager
async def lifespan(app: FastAPI):
    mongo_connection.init()
    if not _MCP_ENABLED:
        yield
        return
    # Imported here so MCP_ENABLED=0 avoids importing the mcp package entirely.
    from .mcp_server import create_mcp_server

    sub_app = create_mcp_server().streamable_http_app()
    _mcp_dispatch.current = sub_app
    try:
        # Starlette does not propagate lifespan to mounted sub-apps, so run the
        # MCP session manager's lifespan explicitly.
        async with sub_app.router.lifespan_context(sub_app):
            yield
    finally:
        _mcp_dispatch.current = None


def _anki_sched(icard) -> dict:
    return {
        "type": icard.anki_type,
        "queue": icard.anki_queue,
        "due": icard.anki_due,
        "ivl": icard.anki_ivl,
        "factor": icard.anki_factor,
        "reps": icard.anki_reps,
        "lapses": icard.anki_lapses,
        "last_rev": icard.last_rev,
        "crt": icard.anki_crt,
    }


def _refresh_imported_state(user: User, card: Card, icard) -> None:
    """Adopt Anki scheduling for a re-imported card.

    Skips cards studied in smarthole after the Anki data, which keep their
    local progress. (Ordering backfill happens in the import loop.)
    """
    state = CardState.objects(user=user, card=card).first()
    if state is None:
        return
    anki_last = fsrs_service.ensure_aware(icard.last_rev)
    introduced = fsrs_service.ensure_aware(state.introduced_at)
    if (
        state.reps > 0
        and introduced is not None
        and (anki_last is None or introduced >= anki_last)
    ):
        return
    adopted = fsrs_service.state_from_anki(_anki_sched(icard))
    state.update(
        state=adopted["state"],
        step=adopted["step"],
        stability=adopted["stability"],
        difficulty=adopted["difficulty"],
        due=adopted["due"],
        last_review=adopted["last_review"],
        reps=adopted["reps"],
        lapses=adopted["lapses"],
    )


def create_app() -> FastAPI:
    app = FastAPI(title="smarthole", lifespan=lifespan)

    @app.middleware("http")
    async def observe_http_metrics(request, call_next):
        import time

        from .metrics import observe_request

        start = time.perf_counter()
        response = await call_next(request)
        if request.url.path != "/metrics":
            observe_request(
                request, response.status_code, time.perf_counter() - start
            )
        return response

    @app.get("/metrics")
    def metrics():
        """Prometheus exposition for the CloudWatch agent scraper.

        No auth: nginx only proxies this path from loopback (see
        deploy/smarthole.conf), so it is not reachable from the internet.
        """
        from .metrics import render_metrics

        body, content_type = render_metrics()
        return Response(content=body, media_type=content_type)

    @app.middleware("http")
    async def ensure_mongo_connection(request, call_next):
        try:
            get_connection()
        except Exception:
            try:
                mongo_connection.init()
                get_connection()
            except Exception as exc:
                return JSONResponse(
                    {
                        "detail": (
                            "Database not connected "
                            f"({exc}). Check MONGO_PWD/MONGO_DB_NAME and "
                            "that TESTING is unset."
                        )
                    },
                    status_code=500,
                )
        return await call_next(request)

    @app.post("/api/register", status_code=201)
    def register(body: AuthBody):
        email = body.email.lower()
        if User.objects(email=email).first():
            raise HTTPException(status.HTTP_409_CONFLICT, "Email already registered")
        user = User(email=email, pw_hash=hash_password(body.password)).save()
        session = create_session(user)
        return _session_response(session.session_id, {"email": email}, 201)

    @app.post("/api/login")
    def login(body: AuthBody):
        user = User.objects(email=body.email.lower()).first()
        if user is None or not verify_password(body.password, user.pw_hash):
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid credentials")
        session = create_session(user)
        return _session_response(session.session_id, {"email": user.email})

    @app.post("/api/logout")
    def logout(
        user: User = Depends(get_current_user),
        session_id: str | None = Cookie(default=None, alias=SESSION_COOKIE),
    ):
        if session_id:
            destroy_session(session_id)
        resp = Response(content='{"ok": true}', media_type="application/json")
        resp.delete_cookie(SESSION_COOKIE)
        return resp

    @app.get("/api/me")
    def me(user: User = Depends(get_current_user)):
        return {
            "email": user.email,
            "is_admin": (user.email or "").lower() in _admin_emails(),
        }

    @app.get("/api/config")
    def config():
        try:
            client_id = get_google_client_id()
        except RuntimeError:
            client_id = None
        return {"googleClientId": client_id}

    @app.post("/api/google")
    def google_login(body: GoogleBody):
        info = verify_google_token(body.token)
        user = User.objects(email=info["email"]).first()
        if user is None:
            user = User(
                email=info["email"],
                name=info["name"],
                picture=info["picture"],
                google_sub=info["sub"],
            ).save()
        else:
            updates = {}
            if info["name"] and user.name != info["name"]:
                updates["name"] = info["name"]
            if info["picture"] and user.picture != info["picture"]:
                updates["picture"] = info["picture"]
            if info["sub"] and user.google_sub != info["sub"]:
                updates["google_sub"] = info["sub"]
            if updates:
                user.update(**{f"set__{k}": v for k, v in updates.items()})
                user.reload()
        session = create_session(user)
        return _session_response(session.session_id, {"email": user.email})

    @app.get("/api/decks")
    def list_decks(user: User = Depends(get_current_user)):
        decks = list(Deck.objects(owner=user))
        # Tiny (id, suspended) projections only: full Card documents carry
        # the HTML and embedding vectors, which dwarf what this view needs.
        # values_list never dereferences, so this stays one small query
        # per deck no matter how large the decks are.
        cards_by_deck: dict[str, list] = {}
        active_by_deck: dict[str, list] = {}
        for deck in decks:
            key = str(deck.id)
            rows = Card.objects(deck=deck, deleted__ne=True).values_list(
                "id", "suspended"
            )
            card_ids = []
            active_ids = []
            for card_id, suspended in rows:
                card_ids.append(card_id)
                if not suspended:
                    active_ids.append(card_id)
            cards_by_deck[key] = card_ids
            active_by_deck[key] = active_ids
        # One state query for all decks; per-deck due/new/due_today/new_due
        # tallies are computed in Python. Raw collection access keeps the
        # card reference as an id (ORM access would fetch every Card
        # document, embeddings included).
        now = utcnow()
        day_start = _day_start()
        tomorrow = day_start + timedelta(days=1)
        counts: dict[str, dict[str, int]] = {
            str(deck.id): {
                "due": 0,
                "new": 0,
                "due_today": 0,
                "introduced": 0,
                "unseen_due": 0,
            }
            for deck in decks
        }
        deck_of: dict = {}
        for key, ids in active_by_deck.items():
            for card_id in ids:
                deck_of[card_id] = key
        all_active = [i for ids in active_by_deck.values() for i in ids]
        if all_active:
            coll = CardState._get_collection()
            for s in coll.find(
                {"user": user.id, "card": {"$in": all_active}},
                {"card": 1, "reps": 1, "due": 1, "introduced_at": 1},
            ):
                entry = counts.get(deck_of.get(s["card"]))
                if entry is None:
                    continue
                reps = s.get("reps") or 0
                due = s.get("due")
                aware_due = (
                    fsrs_service.ensure_aware(due) if due is not None else None
                )
                if reps > 0 and aware_due is not None and aware_due <= now:
                    entry["due"] += 1
                if reps == 0:
                    entry["new"] += 1
                    if aware_due is not None and aware_due <= now:
                        entry["unseen_due"] += 1
                introduced = s.get("introduced_at")
                if (
                    introduced is not None
                    and fsrs_service.ensure_aware(introduced) >= day_start
                ):
                    entry["introduced"] += 1
                if reps > 0 and aware_due is not None and aware_due < tomorrow:
                    entry["due_today"] += 1
        out = []
        for deck in decks:
            key = str(deck.id)
            entry = counts[key]
            out.append(
                {
                    "id": key,
                    "name": deck.name,
                    "total": len(cards_by_deck[key]),
                    "due": entry["due"],
                    "due_today": entry["due_today"],
                    "new": entry["new"],
                    "new_cards_per_day": deck.new_cards_per_day,
                    "new_order": _deck_new_order(deck),
                    "new_limit": _deck_new_limit(deck),
                    "new_due": min(
                        entry["unseen_due"],
                        max(0, _deck_new_limit(deck) - entry["introduced"]),
                    ),
                }
            )
        return {"decks": out}

    @app.put("/api/decks/{deck_id}")
    def update_deck(
        body: DeckSettingsBody, deck_id: str, user: User = Depends(get_current_user)
    ):
        """Update a deck's new-card budget and gather order (partial)."""
        try:
            deck = Deck.objects(owner=user, id=deck_id).first()
        except Exception:
            deck = None
        if deck is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Deck not found")
        if body.new_cards_per_day is not None:
            if body.new_cards_per_day == 0:
                deck.update(unset__new_cards_per_day=True)
                deck.reload()
            else:
                if not 1 <= body.new_cards_per_day <= 1000:
                    raise HTTPException(
                        status.HTTP_400_BAD_REQUEST,
                        "new_cards_per_day must be 1-1000 (0 resets to default)",
                    )
                deck.update(set__new_cards_per_day=body.new_cards_per_day)
        if body.new_order is not None:
            if body.new_order not in ("position", "newest"):
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST,
                    'new_order must be "position" or "newest"',
                )
            deck.update(set__new_order=body.new_order)
        deck.reload()
        return {
            "id": str(deck.id),
            "name": deck.name,
            "new_cards_per_day": deck.new_cards_per_day,
            "new_order": _deck_new_order(deck),
            "new_limit": _deck_new_limit(deck),
        }

    @app.get("/api/decks/{deck_id}/cards")
    def browse_deck(
        deck_id: str,
        sort: Literal["due", "last_review", "created_at", "card_number"] = Query(
            default="due"
        ),
        direction: Literal["asc", "desc"] = Query(default="asc"),
        skip: int = Query(default=0, ge=0),
        limit: int = Query(default=20, ge=1, le=100),
        q: str | None = Query(default=None),
        show_deleted: bool = Query(default=False),
        mcp_only: bool = Query(default=False),
        suspended_only: bool = Query(default=False),
        tag: str | None = Query(default=None),
        user: User = Depends(get_current_user),
    ):
        deck = Deck.objects(owner=user, id=deck_id).first()
        if deck is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Deck not found")
        # Single-tag filter (exact, lowercased like stored tags).
        tag_needle = (tag or "").strip().lower() or None
        # Default view hides logically deleted cards; show_deleted=True
        # shows *only* deleted cards (for restore / permanent delete).
        # __ne matches pre-migration cards that lack the field entirely.
        if show_deleted:
            cards_query = Card.objects(deck=deck, deleted=True)
        else:
            cards_query = Card.objects(deck=deck, deleted__ne=True)
        # MCP / suspended filters show *only* matching cards, parallel to
        # show_deleted. Pre-migration cards lacking the flags read as
        # False, so they are excluded when the filter is on.
        if mcp_only:
            cards_query = cards_query.filter(created_via_mcp=True)
        if suspended_only:
            cards_query = cards_query.filter(suspended=True)
        if tag_needle:
            cards_query = cards_query.filter(tags=tag_needle)
        if q and q.strip():
            needle = q.strip()
            cards_query = cards_query.filter(
                Q(front_html__icontains=needle) | Q(back_html__icontains=needle)
            )
        # ids only: never materialize full Card documents (HTML + embedding
        # vectors) for the whole deck to serve one page of rows.
        card_ids = list(cards_query.values_list("id"))
        if sort in ("created_at", "card_number"):
            # Card-field sorts page the cards first (nulls last), then load
            # the matching states in that order.
            states, total = _paged_states_by_card_field(
                user, cards_query, card_ids, sort, direction, skip, limit
            )
        else:
            total = (
                CardState.objects(user=user, card__in=card_ids).count()
                if card_ids
                else 0
            )
            states = _paged_states(user, card_ids, sort, direction, skip, limit)
        # Reuse the dereferenced page cards directly: the old
        # Card.objects(id__in=[s.card.id ...]) lookup re-fetched the same
        # documents a second time.
        cards = {}
        for s in states:
            try:
                card = s.card
            except Exception:
                continue
            if card is None:
                continue
            cards[card.id] = card
        tomorrow = _day_start() + timedelta(days=1)

        def _row_for(state, card):
            try:
                number = card.card_number or _ensure_card_number(card)
            except Exception:
                number = getattr(card, "card_number", None)
            return {
                "card_id": str(card.id),
                "card_number": number,
                "front_text": plain_text(card.front_html),
                "due": state.due.isoformat() if state.due else None,
                "last_review": state.last_review.isoformat()
                if state.last_review
                else None,
                "created_at": card.created_at.isoformat()
                if getattr(card, "created_at", None)
                else None,
                "state": state.state,
                "reps": state.reps,
                "suspended": card.suspended,
                "deleted": bool(card.deleted),
                "tags": list(card.tags or []),
                "created_via_mcp": bool(getattr(card, "created_via_mcp", False)),
                "due_today": (
                    state.reps > 0
                    and not card.suspended
                    and state.due is not None
                    and fsrs_service.ensure_aware(state.due) < tomorrow
                ),
            }

        rows = []
        for s in states:
            card = cards.get(s.card.id)
            if card is None:
                continue
            rows.append(_row_for(s, card))
        extra_similar = 0
        # Embedding-similarity supplement: exact substring matches come
        # first (due-sorted above); close vector matches are appended on the
        # first page only, so later pages stay stable. Skipped when the
        # deleted/suspended/MCP filters narrow the view, and degrades to
        # exact-only when embeddings are unavailable.
        needle = (q or "").strip()
        if (
            needle
            and skip == 0
            and not show_deleted
            and not mcp_only
            and not suspended_only
            and not tag_needle
        ):
            try:
                query_vector, _ = embeddings.embed_text(
                    embeddings.card_embedding_text(needle, "")
                )
                similar = embeddings.similar_cards(
                    Card._get_collection(),
                    query_vector,
                    deck_ids=[deck.id],
                    limit=20,
                    min_score=_related_min_score(),
                )
                exact_ids = {str(i) for i in card_ids}
                seen = {r["card_id"] for r in rows} | exact_ids
                for hit in similar:
                    hid = str(hit["_id"])
                    if hid in exact_ids or hid in seen:
                        continue
                    seen.add(hid)
                    state = CardState.objects(user=user, card=hid).first()
                    if state is None:
                        continue
                    try:
                        card = state.card
                    except Exception:
                        continue
                    if (
                        card is None
                        or card.deleted
                        or str(card.deck.id) != str(deck.id)
                    ):
                        continue
                    rows.append(_row_for(state, card))
                    extra_similar += 1
            except Exception as exc:
                logger.warning("browse similarity search unavailable: %s", exc)
        return {"cards": rows, "total": total + extra_similar}

    @app.get("/api/decks/{deck_id}/duplicates")
    def check_duplicates(
        deck_id: str,
        front: str = Query(default=""),
        back: str = Query(default=""),
        user: User = Depends(get_current_user),
    ):
        """Warn about existing cards near-identical to a prospective new one.

        Exact substring matches come first (kind "exact"); embedding-similar
        cards above the related threshold follow (kind "similar"). The
        similarity part degrades to exact-only when embeddings are
        unavailable — a warning is better than none.
        """
        deck = Deck.objects(owner=user, id=deck_id).first()
        if deck is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Deck not found")
        needle_front = (front or "").strip()
        needle_back = (back or "").strip()
        if not needle_front and not needle_back:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "Provide front and/or back text to check",
            )
        exact_ids: set = set()
        duplicates = []
        exact_query = Card.objects(deck=deck, deleted__ne=True)
        if needle_front and needle_back:
            exact_query = exact_query.filter(
                Q(front_html__icontains=needle_front)
                | Q(back_html__icontains=needle_back)
            )
        elif needle_front:
            exact_query = exact_query.filter(
                front_html__icontains=needle_front
            )
        else:
            exact_query = exact_query.filter(back_html__icontains=needle_back)
        for card in exact_query.limit(5):
            exact_ids.add(str(card.id))
            duplicates.append(
                {
                    "card_id": str(card.id),
                    "front_text": plain_text(card.front_html),
                    "kind": "exact",
                    "score": None,
                }
            )
        try:
            query_vector, _ = embeddings.embed_text(
                embeddings.card_embedding_text(needle_front, needle_back)
            )
            similar = embeddings.similar_cards(
                Card._get_collection(),
                query_vector,
                deck_ids=[deck.id],
                limit=5,
                min_score=_related_min_score(),
            )
        except Exception as exc:
            logger.warning("duplicate similarity check unavailable: %s", exc)
            similar = []
        for hit in similar:
            hid = str(hit["_id"])
            if hid in exact_ids:
                continue
            duplicates.append(
                {
                    "card_id": hid,
                    "front_text": plain_text(hit.get("front_html") or ""),
                    "kind": "similar",
                    "score": round(float(hit.get("score") or 0), 4),
                }
            )
        return {"duplicates": duplicates}

    @app.post("/api/cards", status_code=201)
    def create_card(body: CardBody, user: User = Depends(get_current_user)):
        if not body.front.strip() or not body.back.strip():
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, "front and back must be non-empty"
            )
        try:
            deck = Deck.objects(owner=user, id=body.deck_id).first()
        except Exception:
            deck = None
        if deck is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Deck not found")
        existing = Card.objects(deck=deck).only("new_position")
        new_position = max((c.new_position or 0 for c in existing), default=0) + 1
        card = Card(
            deck=deck,
            card_number=_next_card_number(),
            front_html=apkg_import.render_plain_text(body.front),
            back_html=apkg_import.render_plain_text(body.back),
            new_position=new_position,
            created_via_mcp=False,
        ).save()
        # Best-effort: a missing key or API failure just leaves the card
        # unembedded until the backfill script runs.
        embeddings.refresh_card_embedding(card)
        CARDS_CREATED.labels(via="web").inc()
        CardState(
            user=user,
            card=card,
            new_position=new_position,
            **fsrs_service.fresh_state(),
        ).save()
        return {"card_id": str(card.id), "deck_id": str(deck.id)}

    @app.put("/api/cards/{card_id}")
    def update_card(
        card_id: str, body: CardUpdateBody, user: User = Depends(get_current_user)
    ):
        if not body.front.strip() or not body.back.strip():
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, "front and back must be non-empty"
            )
        try:
            card = Card.objects(id=card_id).first()
        except Exception:
            card = None
        if card is None or card.deck.owner.id != user.id or card.deleted:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Card not found")
        card.update(
            set__front_html=apkg_import.render_plain_text(body.front),
            set__back_html=apkg_import.render_plain_text(body.back),
        )
        card.reload()
        embeddings.refresh_card_embedding(card)
        CARDS_UPDATED.labels(via="web").inc()
        return {
            "card_id": str(card.id),
            "deck_id": str(card.deck.id),
            "front_html": card.front_html,
            "back_html": card.back_html,
        }

    @app.patch("/api/cards/{card_id}/tags")
    def set_card_tags(
        card_id: str, body: CardTagsBody, user: User = Depends(get_current_user)
    ):
        """Replace a card's tags (lowercased, deduped)."""
        try:
            tags = normalize_tags(body.tags)
        except ValueError as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
        try:
            card = Card.objects(id=card_id).first()
        except Exception:
            card = None
        if card is None or card.deck.owner.id != user.id or card.deleted:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Card not found")
        card.update(set__tags=tags)
        card.reload()
        return {"card_id": str(card.id), "tags": list(card.tags or [])}

    @app.post("/api/cards/bulk-tags")
    def bulk_tag_cards(
        body: BulkTagsBody, user: User = Depends(get_current_user)
    ):
        """Add and/or remove tags on many cards at once."""
        try:
            add = normalize_tags(body.add)
            remove = normalize_tags(body.remove)
        except ValueError as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
        if not body.card_ids:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, "card_ids must be non-empty"
            )
        updated = 0
        for card_id in set(body.card_ids):
            try:
                card = Card.objects(id=card_id).first()
            except Exception:
                card = None
            if card is None or card.deck.owner.id != user.id or card.deleted:
                continue
            current = list(card.tags or [])
            for tag in add:
                if tag not in current:
                    current.append(tag)
            current = [tag for tag in current if tag not in remove]
            try:
                normalize_tags(current)
            except ValueError:
                continue
            card.update(set__tags=current)
            updated += 1
        return {"updated": updated}

    @app.post("/api/cards/{card_id}/ai-review")
    def ai_review_card(
        card_id: str,
        body: AiReviewBody | None = None,
        user: User = Depends(get_current_user),
    ):
        try:
            card = Card.objects(id=card_id).first()
        except Exception:
            card = None
        if card is None or card.deck.owner.id != user.id or card.deleted:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Card not found")
        mode = (body.mode if body else "split") or "split"
        question = (body.question if body else None) or None
        if mode == "custom":
            if not (question or "").strip():
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST,
                    "A question is required for a custom AI review",
                )
            try:
                answer, model = ai_review.answer_question_with_ai(
                    card.front_html, card.back_html, question.strip()
                )
            except RuntimeError as exc:
                raise HTTPException(
                    status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)
                ) from exc
            except Exception as exc:
                raise HTTPException(
                    status.HTTP_502_BAD_GATEWAY, f"AI review failed: {exc}"
                ) from exc
            return {"answer": answer, "model": model}
        try:
            suggestions, model = ai_review.review_card_with_ai(
                card.front_html, card.back_html
            )
        except RuntimeError as exc:
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)
            ) from exc
        except Exception as exc:
            raise HTTPException(
                status.HTTP_502_BAD_GATEWAY, f"AI review failed: {exc}"
            ) from exc
        return {"suggestions": suggestions, "model": model}

    @app.get("/api/cards/{card_id}/ai-review/stream")
    def ai_review_stream(
        card_id: str,
        mode: Literal["split", "custom"] = Query(default="split"),
        question: str | None = Query(default=None),
        user: User = Depends(get_current_user),
    ):
        try:
            card = Card.objects(id=card_id).first()
        except Exception:
            card = None
        if card is None or card.deck.owner.id != user.id or card.deleted:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Card not found")
        if mode == "custom" and not (question or "").strip():
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "A question is required for a custom AI review",
            )
        front_html, back_html = card.front_html, card.back_html
        clean_question = (question or "").strip() or None

        def stream_lines():
            def line(obj) -> bytes:
                return (json.dumps(obj) + "\n").encode("utf-8")

            try:
                chunks: list[str] = []
                for delta in ai_review.stream_review_with_ai(
                    front_html, back_html, mode=mode, question=clean_question
                ):
                    chunks.append(delta)
                    yield line({"delta": delta})
                full = "".join(chunks)
                if mode == "custom":
                    yield line(
                        {
                            "done": True,
                            "answer": full.strip(),
                            "model": ai_review.AI_MODEL,
                        }
                    )
                else:
                    try:
                        suggestions = ai_review.parse_suggestions(full)
                    except Exception as exc:
                        yield line({"error": f"AI reply was not valid JSON: {exc}"})
                        return
                    yield line(
                        {
                            "done": True,
                            "suggestions": suggestions,
                            "model": ai_review.AI_MODEL,
                        }
                    )
            except RuntimeError as exc:
                yield line({"error": str(exc), "status": 503})
            except ValueError as exc:
                yield line({"error": str(exc), "status": 400})
            except Exception as exc:
                yield line({"error": f"AI review failed: {exc}", "status": 502})

        return StreamingResponse(
            stream_lines(), media_type="application/x-ndjson"
        )

    @app.post("/api/cards/generate")
    def generate_cards(body: GenerateBody, user: User = Depends(get_current_user)):
        """Propose Anki cards from pasted content (no writes).

        The caller verifies with checkboxes and creates the chosen ones via
        POST /api/cards. Content is capped at GENERATE_MAX_CHARS.
        """
        try:
            deck = Deck.objects(owner=user, id=body.deck_id).first()
        except Exception:
            deck = None
        if deck is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Deck not found")
        content = (body.content or "").strip()
        if not content:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, "Content must be non-empty"
            )
        if len(content) > ai_review.GENERATE_MAX_CHARS:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                f"Content must be at most {ai_review.GENERATE_MAX_CHARS} characters",
            )
        try:
            suggestions, model = ai_review.propose_cards_from_text(content)
        except RuntimeError as exc:
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)
            ) from exc
        except ValueError as exc:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, str(exc)
            ) from exc
        except Exception as exc:
            raise HTTPException(
                status.HTTP_502_BAD_GATEWAY, f"Card generation failed: {exc}"
            ) from exc
        return {"suggestions": suggestions, "model": model}

    @app.post("/api/chat")
    def deck_chat(body: ChatBody, user: User = Depends(get_current_user)):
        """Answer a study question using the caller's cards as context.

        Embeds the message, retrieves the most similar cards (all decks, or
        just ``deck_ids``), and answers tutor-style with those cards named.
        """
        from .apkg_import import html_to_text

        message = (body.message or "").strip()
        if not message:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, "A message is required"
            )
        if body.deck_ids:
            decks = []
            for did in body.deck_ids:
                try:
                    deck = Deck.objects(owner=user, id=did).first()
                except Exception:
                    deck = None
                if deck is None:
                    raise HTTPException(
                        status.HTTP_404_NOT_FOUND, "Deck not found"
                    )
                decks.append(deck)
            deck_ids = [d.id for d in decks]
        else:
            deck_ids = [d.id for d in Deck.objects(owner=user)]
        try:
            query_vector, _ = embeddings.embed_text(
                embeddings.card_embedding_text(message, "")
            )
        except RuntimeError as exc:
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)
            ) from exc
        except Exception as exc:
            raise HTTPException(
                status.HTTP_502_BAD_GATEWAY, f"Chat failed: {exc}"
            ) from exc
        try:
            rows = embeddings.similar_cards(
                Card._get_collection(),
                query_vector,
                deck_ids=deck_ids or None,
                limit=CHAT_CONTEXT_CARDS,
                min_score=_related_min_score(),
            )
        except Exception as exc:
            logger.warning("deck chat retrieval unavailable: %s", exc)
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Similarity search is unavailable "
                "(embeddings or the vector index are not configured)",
            ) from exc
        context = []
        cited = []
        if rows:
            by_id = {
                c.id: c
                for c in Card.objects(id__in=[r["_id"] for r in rows])
                if not c.deleted and not c.suspended
            }
            deck_names = {d.id: d.name for d in Deck.objects(id__in=list(deck_ids))} if deck_ids else {}
            for r in rows:
                card = by_id.get(r["_id"])
                if card is None:
                    continue
                front = html_to_text(card.front_html or "")
                back = html_to_text(card.back_html or "")
                deck_name = deck_names.get(card.deck.id, "")
                context.append(
                    {"front": front, "back": back, "deck_name": deck_name}
                )
                cited.append(
                    {
                        "card_id": str(card.id),
                        "front_text": plain_text(card.front_html),
                        "deck_name": deck_name,
                        "score": round(float(r.get("score") or 0), 4),
                    }
                )
        history = (
            [{"role": m.role, "text": m.text} for m in (body.history or [])]
            if body.history
            else None
        )
        try:
            answer, model = ai_review.answer_chat_with_ai(message, context, history)
        except RuntimeError as exc:
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)
            ) from exc
        except Exception as exc:
            raise HTTPException(
                status.HTTP_502_BAD_GATEWAY, f"Chat failed: {exc}"
            ) from exc
        return {"answer": answer, "model": model, "cards": cited}

    @app.delete("/api/cards/{card_id}")
    def delete_card(
        card_id: str,
        permanent: bool = Query(default=False),
        user: User = Depends(get_current_user),
    ):
        """Delete a card.

        Default is a logical delete (``deleted`` flag): the card, its
        scheduling state, and its review history are all kept so the card
        can be restored. ``?permanent=true`` hard-deletes the card *and*
        its schedule/reviews — the only path that removes that metadata.
        """
        try:
            card = Card.objects(id=card_id).first()
        except Exception:
            card = None
        if card is None or card.deck.owner.id != user.id:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Card not found")
        if permanent:
            CardState.objects(card=card).delete()
            Review.objects(card=card).delete()
            card.delete()
            return {"deleted": card_id, "permanent": True}
        if not card.deleted:
            card.update(set__deleted=True, set__deleted_at=utcnow())
        return {"deleted": card_id, "permanent": False}

    @app.post("/api/cards/{card_id}/restore")
    def restore_card(card_id: str, user: User = Depends(get_current_user)):
        """Undelete a logically deleted card (schedule/history are intact)."""
        try:
            card = Card.objects(id=card_id).first()
        except Exception:
            card = None
        if card is None or card.deck.owner.id != user.id:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Card not found")
        if card.deleted:
            card.update(set__deleted=False, unset__deleted_at=True)
        return {"restored": card_id}

    @app.post("/api/cards/{card_id}/suspend")
    def suspend_card(card_id: str, user: User = Depends(get_current_user)):
        """Suspend a card: it stays in Browse but leaves the review queue."""
        try:
            card = Card.objects(id=card_id).first()
        except Exception:
            card = None
        if card is None or card.deck.owner.id != user.id or card.deleted:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Card not found")
        if not card.suspended:
            card.update(set__suspended=True)
        return {"suspended": card_id}

    @app.post("/api/cards/{card_id}/unsuspend")
    def unsuspend_card(card_id: str, user: User = Depends(get_current_user)):
        """Return a suspended card to the review queue."""
        try:
            card = Card.objects(id=card_id).first()
        except Exception:
            card = None
        if card is None or card.deck.owner.id != user.id or card.deleted:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Card not found")
        if card.suspended:
            card.update(set__suspended=False)
        return {"unsuspended": card_id}

    @app.put("/api/cards/{card_id}/due")
    def set_card_due(card_id: str, body: DueBody, user: User = Depends(get_current_user)):
        """Reschedule a card by setting its due date (ISO datetime)."""
        try:
            due = fsrs_service.ensure_aware(datetime.fromisoformat(body.due))
        except (ValueError, TypeError):
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, "due must be an ISO datetime"
            ) from None
        if due is None:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, "due must be an ISO datetime"
            )
        try:
            card = Card.objects(id=card_id).first()
        except Exception:
            card = None
        if card is None or card.deck.owner.id != user.id or card.deleted:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Card not found")
        state = CardState.objects(user=user, card=card).first()
        if state is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "No state for this card")
        state.update(set__due=due)
        state.reload()
        return {"card_id": card_id, "due": state.due.isoformat()}

    @app.get("/api/cards/{card_id}")
    def get_card(card_id: str, user: User = Depends(get_current_user)):
        """Full review payload for one card (used to queue a related card)."""
        try:
            card = Card.objects(id=card_id).first()
        except Exception:
            card = None
        if card is None or card.deck.owner.id != user.id or card.deleted:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Card not found")
        state = CardState.objects(user=user, card=card).first()
        if state is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "No state for this card")
        return _present_state(state, fsrs_service.get_scheduler(user))

    @app.get("/api/cards/{card_id}/related")
    def related_cards(
        card_id: str,
        limit: int = Query(default=3, ge=1, le=10),
        user: User = Depends(get_current_user),
    ):
        """Cards most similar to this one, for the review "related" hint.

        Returns only cards at or above RELATED_MIN_SCORE. When embeddings
        are unavailable (no key, no vector index) the list is empty with
        ``unavailable: True`` so the UI can hide the hint.
        """
        try:
            card = Card.objects(id=card_id).first()
        except Exception:
            card = None
        if card is None or card.deck.owner.id != user.id or card.deleted:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Card not found")
        try:
            rows = find_related_cards(user, card, limit=limit)
        except Exception as exc:
            logger.warning("related search unavailable: %s", exc)
            return {"cards": [], "unavailable": True}
        return {"cards": rows, "unavailable": False}

    @app.post("/api/import", status_code=201)
    def import_apkg(
        file: UploadFile = File(...),
        stream: bool = Query(default=False),
        user: User = Depends(get_current_user),
    ):
        name = (file.filename or "").lower()
        if not name.endswith((".apkg", ".colpkg")):
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, "Upload a .apkg or .colpkg file"
            )
        with tempfile.NamedTemporaryFile(suffix=".apkg", delete=False) as tmp:
            shutil.copyfileobj(file.file, tmp)
            tmp_path = tmp.name

        def run_save(result):
            """Yield ("save", done, total); return the result payload dict."""
            filename_to_url = _store_media(result.media)
            total = sum(len(ideck.cards) for ideck in result.decks)
            done = 0
            imported = 0
            for ideck in result.decks:
                deck = Deck.objects(owner=user, name=ideck.name).first()
                if deck is None:
                    deck = Deck(
                        owner=user, name=ideck.name, source_apkg=file.filename
                    ).save()
                existing = {
                    (c.anki_nid, c.anki_ord): c for c in Card.objects(deck=deck)
                }
                for icard in ideck.cards:
                    key = (icard.anki_nid, icard.anki_ord)
                    old = existing.get(key)
                    if old is None:
                        existing[key] = None
                        card = Card(
                            deck=deck,
                            card_number=_next_card_number(),
                            front_html=apkg_import.rewrite_media_refs(
                                icard.front_html, filename_to_url
                            ),
                            back_html=apkg_import.rewrite_media_refs(
                                icard.back_html, filename_to_url
                            ),
                            anki_nid=icard.anki_nid,
                            anki_ord=icard.anki_ord,
                            anki_guid=icard.anki_guid,
                            suspended=icard.suspended,
                            new_position=icard.anki_due,
                        ).save()
                        CardState(
                            user=user,
                            card=card,
                            new_position=icard.anki_due,
                            **fsrs_service.state_from_anki(_anki_sched(icard)),
                        ).save()
                        imported += 1
                    else:
                        if not old.new_position and icard.anki_due:
                            old.update(set__new_position=icard.anki_due)
                            skipped = CardState.objects(user=user, card=old).first()
                            if skipped is not None and not skipped.new_position:
                                skipped.update(set__new_position=icard.anki_due)
                        if icard.suspended != old.suspended:
                            old.update(set__suspended=icard.suspended)
                        if result.scheduling:
                            _refresh_imported_state(user, old, icard)
                    done += 1
                    if done == total or done % apkg_import.PROGRESS_EVERY == 0:
                        yield ("save", done, total)
            return {
                "imported": imported,
                "decks": len(result.decks),
                "scheduling": result.scheduling,
                "due": _review_due_count(user),
            }

        def drain(gen):
            while True:
                try:
                    next(gen)
                except StopIteration as stop:
                    return stop.value

        def stream_lines():
            """NDJSON progress events, ending with a complete (or error) line.

            With ``?stream=true`` the parse and save phases each report cards
            processed, so the import button can show live progress.
            """

            def line(obj) -> bytes:
                return (json.dumps(obj) + "\n").encode("utf-8")

            try:
                yield line({"stage": "upload", "done": 1, "total": 1})
                events = apkg_import.parse_apkg_events(tmp_path)
                while True:
                    try:
                        stage, done, total = next(events)
                    except StopIteration as stop:
                        parsed = stop.value
                        break
                    yield line({"stage": stage, "done": done, "total": total})
                save = run_save(parsed)
                while True:
                    try:
                        _stage, done, total = next(save)
                    except StopIteration as stop:
                        payload = stop.value
                        break
                    yield line({"stage": "save", "done": done, "total": total})
                yield line({"complete": True, "result": payload})
            except Exception as exc:
                yield line({"error": f"Bad package: {exc}"})
            finally:
                Path(tmp_path).unlink(missing_ok=True)

        if stream:
            return StreamingResponse(stream_lines(), media_type="application/x-ndjson")
        try:
            result = apkg_import.parse_apkg(tmp_path)
        except Exception as exc:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, f"Bad package: {exc}"
            ) from exc
        finally:
            Path(tmp_path).unlink(missing_ok=True)
        return drain(run_save(result))

    @app.get("/api/export")
    def export_decks(
        deck_ids: str = Query(...), user: User = Depends(get_current_user)
    ):
        """Export one or more decks as a single .apkg file (Anki format).

        Takes a comma-separated list of deck ids in ``deck_ids``. Builds a
        fresh Anki collection containing those decks' non-deleted cards
        (Basic notes: Front/Back HTML) and returns the packaged file.
        Scheduling and media references are not carried over.
        """
        from fastapi.responses import FileResponse
        from starlette.background import BackgroundTask

        ids = [d.strip() for d in (deck_ids or "").split(",") if d.strip()]
        if not ids:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, "deck_ids must list at least one deck"
            )
        decks = []
        for did in ids:
            try:
                deck = Deck.objects(owner=user, id=did).first()
            except Exception:
                deck = None
            if deck is None:
                raise HTTPException(status.HTTP_404_NOT_FOUND, "Deck not found")
            decks.append(deck)
        tmpdir = tempfile.mkdtemp(prefix="smarthole-export-")
        out_path = str(Path(tmpdir) / "export.apkg")
        try:
            _export_apkg(decks, out_path)
        except Exception as exc:
            shutil.rmtree(tmpdir, ignore_errors=True)
            raise HTTPException(
                status.HTTP_502_BAD_GATEWAY, f"Export failed: {exc}"
            ) from exc
        if len(decks) == 1:
            safe = re.sub(r"[^A-Za-z0-9 _.-]+", "", decks[0].name).strip() or "deck"
            filename = f"{safe}.apkg"
        else:
            filename = "smarthole-export.apkg"
        cleanup = BackgroundTask(shutil.rmtree, tmpdir, True)
        return FileResponse(
            out_path,
            media_type="application/octet-stream",
            filename=filename,
            background=cleanup,
        )

    @app.get("/api/next")
    def next_cards(
        deck_id: str | None = None,
        limit: int = 1,
        exclude: str | None = None,
        user: User = Depends(get_current_user),
    ):
        limit = max(limit, 1)
        deck = None
        if deck_id:
            deck = Deck.objects(owner=user, id=deck_id).first()
            if deck is None:
                raise HTTPException(status.HTTP_404_NOT_FOUND, "Deck not found")
        card_ids = _active_cards(user, deck)
        scheduler = fsrs_service.get_scheduler(user)
        if exclude:
            # Lets the client preload the card after the current one: the
            # current card is still due (ungraded), so skip it explicitly.
            card_ids = [cid for cid in card_ids if str(cid) != exclude]
        out = []
        now = utcnow()
        review_query: dict = {
            "user": user,
            "card__in": card_ids,
            "reps__gt": 0,
            "due__lte": now,
        }
        for s in CardState.objects(**review_query).order_by("due").limit(limit):
            out.append(_present_state(s, scheduler))
        if len(out) < limit:
            for s in _new_queue(user, card_ids, limit - len(out), deck):
                out.append(_present_state(s, scheduler))
        # Earliest future due: when the next card matures (intraday steps).
        upcoming = (
            CardState.objects(user=user, card__in=card_ids, due__gt=now)
            .order_by("due")
            .first()
        )
        next_due_at = None
        if upcoming is not None and upcoming.due is not None:
            # Mongo returns naive UTC; mark it so the client diffs correctly.
            next_due_at = fsrs_service.ensure_aware(upcoming.due).isoformat()
        return {"cards": out, "next_due_at": next_due_at}

    @app.post("/api/review/{card_id}")
    def review_card(
        card_id: str, body: ReviewBody, user: User = Depends(get_current_user)
    ):
        if body.rating not in (1, 2, 3, 4):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "rating must be 1-4")
        card = Card.objects(id=card_id).first()
        if card is None or card.deleted:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Card not found")
        state = CardState.objects(user=user, card=card).first()
        if state is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "No state for this card")
        current = _scheduler_fields(state)
        scheduler = fsrs_service.get_scheduler(user)
        now = utcnow()
        first_grading = state.reps == 0
        updated = fsrs_service.apply_rating(
            current, body.rating, now, scheduler=scheduler
        )
        changes = {
            "state": updated["state"],
            "step": updated["step"],
            "stability": updated["stability"],
            "difficulty": updated["difficulty"],
            "due": updated["due"],
            "last_review": updated["last_review"],
            "reps": updated["reps"],
            "lapses": updated["lapses"],
        }
        if first_grading and state.introduced_at is None:
            changes["introduced_at"] = now
        state.update(**changes)
        Review(
            user=user,
            card=card,
            rating=body.rating,
            reviewed_at=utcnow(),
            next_due=updated["due"],
            stability=updated["stability"],
            difficulty=updated["difficulty"],
        ).save()
        state.reload()
        return _present_state(state, scheduler)

    @app.get("/api/stats")
    def stats(user: User = Depends(get_current_user)):
        deck_ids = [d.id for d in Deck.objects(owner=user)]
        cards = list(Card.objects(deck__in=deck_ids)) if deck_ids else []
        active = {c.id: c for c in cards if not c.suspended and not c.deleted}
        states = (
            list(CardState.objects(user=user, card__in=list(active))) if active else []
        )
        now = utcnow()
        today = _day_start()
        aware = fsrs_service.ensure_aware

        def is_due(s: CardState) -> bool:
            return s.reps > 0 and s.due is not None and aware(s.due) <= now

        new = sum(1 for s in states if s.reps == 0)
        learning = sum(1 for s in states if s.reps > 0 and s.state in (1, 3))
        review = sum(1 for s in states if s.reps > 0 and s.state == 2)
        due = sum(1 for s in states if is_due(s))
        today_reviews = list(Review.objects(user=user, reviewed_at__gte=today))
        studied = len({r.card.id for r in today_reviews})
        goal_target = user.daily_goal or 20
        streak = reminders_service.streak_for_user(user, now, today)
        new_today = sum(
            1 for s in states if s.introduced_at and aware(s.introduced_at) >= today
        )
        grades = [r.rating for r in today_reviews]
        accuracy = (
            round(100 * sum(1 for g in grades if g > 1) / len(grades), 1)
            if grades
            else None
        )
        forecast = []
        for i in range(30):
            day = today + timedelta(days=i)
            nxt = day + timedelta(days=1)
            forecast.append(
                {
                    "date": day.date().isoformat(),
                    "due": sum(
                        1
                        for s in states
                        if s.reps > 0
                        and s.due is not None
                        and day <= aware(s.due) < nxt
                    ),
                }
            )
        visible = [c for c in cards if not c.deleted]
        year_ago = today - timedelta(days=364)
        history_counts: dict[str, int] = {}
        for r in Review.objects(user=user, reviewed_at__gte=year_ago).only(
            "reviewed_at"
        ):
            if r.reviewed_at is None:
                continue
            day = aware(r.reviewed_at).date().isoformat()
            history_counts[day] = history_counts.get(day, 0) + 1
        review_history = [
            {"date": d, "reviews": history_counts[d]}
            for d in sorted(history_counts)
        ]
        added_per_day = []
        for i in range(29, -1, -1):
            day = today - timedelta(days=i)
            nxt = day + timedelta(days=1)
            added_per_day.append(
                {
                    "date": day.date().isoformat(),
                    "added": sum(
                        1
                        for c in visible
                        if c.created_at is not None
                        and day <= aware(c.created_at) < nxt
                    ),
                }
            )
        return {
            "totals": {
                "cards": len(visible),
                "new": new,
                "learning": learning,
                "review": review,
                "suspended": len(visible) - len(active),
                "due": due,
            },
            "today": {
                "studied": studied,
                "new": new_today,
                "reviews": len(today_reviews),
                "accuracy": accuracy,
            },
            "streak": streak,
            "goal": {
                "target": goal_target,
                "studied": studied,
                "met": studied >= goal_target,
            },
            "forecast": forecast,
            "added_per_day": added_per_day,
            "review_history": review_history,
            "retention": _retention_table(user),
            "workload": [
                {
                    "date": entry["date"],
                    "due": entry["due"],
                    "new": sum(
                        _deck_new_limit(d) for d in Deck.objects(owner=user)
                    ),
                }
                for entry in forecast
            ],
        }

    @app.get("/api/preferences")
    def get_preferences(user: User = Depends(get_current_user)):
        """The caller's study preferences (daily goal, email reminders)."""
        return {
            "daily_goal": user.daily_goal or 20,
            "reminder_enabled": bool(user.reminder_enabled),
        }

    @app.put("/api/preferences")
    def update_preferences(
        body: PreferencesBody, user: User = Depends(get_current_user)
    ):
        """Update the caller's study preferences (partial)."""
        updates = {}
        if body.daily_goal is not None:
            if not 1 <= body.daily_goal <= 1000:
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST,
                    "daily_goal must be between 1 and 1000",
                )
            updates["daily_goal"] = body.daily_goal
        if body.reminder_enabled is not None:
            updates["reminder_enabled"] = bool(body.reminder_enabled)
        if updates:
            user.update(**{f"set__{k}": v for k, v in updates.items()})
            user.reload()
        return {
            "daily_goal": user.daily_goal or 20,
            "reminder_enabled": bool(user.reminder_enabled),
        }

    @app.get("/api/fsrs")
    def fsrs_status(user: User = Depends(get_current_user)):
        """Current scheduler weights: tuned or library defaults."""
        from .models import SchedulerConfig

        config = SchedulerConfig.objects(user=user).first()
        review_count = Review.objects(user=user).count()
        return {
            "custom": config is not None,
            "parameters": list(config.parameters) if config else list(fsrs_service.DEFAULT_PARAMETERS),
            "default_parameters": list(fsrs_service.DEFAULT_PARAMETERS),
            "review_count": review_count,
            "reviews_used": config.reviews_used if config else 0,
            "log_loss_before": config.log_loss_before if config else None,
            "log_loss_after": config.log_loss_after if config else None,
            "updated_at": config.updated_at.isoformat() if config and config.updated_at else None,
            "learning_steps": list(config.learning_steps)
            if config and config.learning_steps
            else list(fsrs_service.DEFAULT_LEARNING_STEPS),
            "relearning_steps": list(config.relearning_steps)
            if config and config.relearning_steps
            else list(fsrs_service.DEFAULT_RELEARNING_STEPS),
        }

    @app.put("/api/fsrs/settings")
    def fsrs_settings(
        body: FsrsSettingsBody, user: User = Depends(get_current_user)
    ):
        """Set learning/relearning steps in minutes (tuned weights kept)."""
        if body.learning_steps is None and body.relearning_steps is None:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "Provide learning_steps and/or relearning_steps",
            )
        current = fsrs_service.get_scheduler_steps(user)
        try:
            result = fsrs_service.set_scheduler_steps(
                user,
                body.learning_steps
                if body.learning_steps is not None
                else current["learning_steps"],
                body.relearning_steps
                if body.relearning_steps is not None
                else current["relearning_steps"],
            )
        except ValueError as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
        return result

    @app.post("/api/fsrs/optimize")
    def fsrs_optimize(user: User = Depends(get_current_user)):
        """Tune the user's FSRS weights on their own review history.

        Runs synchronously; larger histories take a few seconds.
        """
        try:
            result = fsrs_service.optimize_parameters(user)
        except ValueError as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
        except Exception as exc:
            raise HTTPException(
                status.HTTP_502_BAD_GATEWAY, f"Optimization failed: {exc}"
            ) from exc
        return result

    @app.post("/api/fsrs/reset")
    def fsrs_reset(user: User = Depends(get_current_user)):
        """Forget tuned weights; return to library defaults."""
        fsrs_service.reset_parameters(user)
        return {"reset": True}

    @app.post("/api/fsrs/reschedule")
    def fsrs_reschedule(user: User = Depends(get_current_user)):
        """Replay every reviewed card's history through the current scheduler.

        Updates stability, difficulty, and due dates; reps, lapses, and
        introduction dates are kept.
        """
        scheduler = fsrs_service.get_scheduler(user)
        rescheduled = 0
        for state in CardState.objects(user=user, reps__gt=0):
            reviews = [
                (r.rating, r.reviewed_at)
                for r in Review.objects(user=user, card=state.card).order_by(
                    "reviewed_at"
                )
                if r.reviewed_at is not None
            ]
            if not reviews:
                continue
            fields = fsrs_service.reschedule_fields(
                _scheduler_fields(state), reviews, scheduler
            )
            state.update(
                state=fields["state"],
                step=fields["step"],
                stability=fields["stability"],
                difficulty=fields["difficulty"],
                due=fields["due"],
                last_review=fields["last_review"],
            )
            rescheduled += 1
        return {"rescheduled": rescheduled}

    @app.get("/api/today")
    def today_progress(user: User = Depends(get_current_user)):
        """Distinct cards studied today (lightweight review-header count)."""
        studied = len(
            {
                r.card.id
                for r in Review.objects(
                    user=user, reviewed_at__gte=_day_start()
                ).only("card")
            }
        )
        return {"studied": studied}

    @app.get("/api/build-info")
    def build_info(user: User = Depends(get_current_user)):
        """When the server last (re)started and from which commit.

        Process start is the honest proxy for "last deploy": every deploy
        restarts uvicorn. The UI build time is baked into the client bundle.
        """
        return {
            "server_started_at": SERVER_STARTED_AT.isoformat(),
            "server_git_sha": _git_sha(),
        }

    @app.post("/api/feedback", status_code=201)
    def submit_feedback(body: FeedbackBody, user: User = Depends(get_current_user)):
        """Submit app feedback; every item starts with status "submitted"."""
        text = (body.text or "").strip()
        if not text:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, "Feedback text must be non-empty"
            )
        fb = Feedback(
            user=user,
            email=user.email,
            username=user.name or "",
            text=text,
            screen=(body.screen or "").strip(),
            status="submitted",
        ).save()
        return _feedback_row(fb)

    @app.get("/api/feedback")
    def list_own_feedback(user: User = Depends(get_current_user)):
        """The caller's own feedback, newest first."""
        items = Feedback.objects(user=user).order_by("-created_at")
        return {"feedback": [_feedback_row(f) for f in items]}

    @app.get("/api/feedback/all")
    def list_all_feedback(
        status: str | None = Query(default=None),
        email: str | None = Query(default=None),
        user: User = Depends(get_current_user),
    ):
        """Everyone's feedback (admin): filter by status and/or user email."""
        _require_admin(user)
        query = Feedback.objects
        if status:
            if status not in FEEDBACK_STATUSES:
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST,
                    f"status must be one of {', '.join(FEEDBACK_STATUSES)}",
                )
            query = query.filter(status=status)
        if email and email.strip():
            query = query.filter(email__icontains=email.strip())
        items = query.order_by("-created_at")
        return {"feedback": [_feedback_row(f) for f in items]}

    @app.patch("/api/feedback/{fb_id}")
    def update_feedback_status(
        fb_id: str, body: FeedbackStatusBody, user: User = Depends(get_current_user)
    ):
        """Change a feedback item's status (admin)."""
        _require_admin(user)
        if body.status not in FEEDBACK_STATUSES:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                f"status must be one of {', '.join(FEEDBACK_STATUSES)}",
            )
        try:
            fb = Feedback.objects(id=fb_id).first()
        except Exception:
            fb = None
        if fb is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Feedback not found")
        fb.update(set__status=body.status)
        fb.reload()
        return _feedback_row(fb)

    @app.get("/api/feedback/export")
    def export_feedback(
        status: str | None = Query(default=None),
        email: str | None = Query(default=None),
        user: User = Depends(get_current_user),
    ):
        """Download the filtered feedback set as CSV (admin)."""
        import csv
        import io

        _require_admin(user)
        query = Feedback.objects
        if status:
            if status not in FEEDBACK_STATUSES:
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST,
                    f"status must be one of {', '.join(FEEDBACK_STATUSES)}",
                )
            query = query.filter(status=status)
        if email and email.strip():
            query = query.filter(email__icontains=email.strip())
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(
            ["id", "email", "username", "status", "screen", "created_at", "text"]
        )
        for f in query.order_by("-created_at"):
            writer.writerow(
                [
                    str(f.id),
                    f.email,
                    f.username or "",
                    f.status,
                    f.screen or "",
                    f.created_at.isoformat() if f.created_at else "",
                    f.text,
                ]
            )
        return Response(
            content=buf.getvalue(),
            media_type="text/csv",
            headers={"content-disposition": 'attachment; filename="feedback.csv"'},
        )

    @app.post("/api/admin/overwrite-dev-from-prod")
    def overwrite_dev_from_prod(
        body: OverwriteDevBody, user: User = Depends(get_current_user)
    ):
        """Replace ALL data in this database with the production database.

        Admin only, and only when this server runs on a non-production
        database (refuses on prod itself). Requires
        ``{"confirm": "overwrite-dev"}`` so a stray click cannot wipe dev.
        User sessions are copied too, so the caller must log in again
        afterwards with a production account.
        """
        from mongoengine.connection import get_db

        from . import mongo_connection

        _require_admin(user)
        if (body.confirm or "") != "overwrite-dev":
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                'Set {"confirm": "overwrite-dev"} to confirm the overwrite',
            )
        prod_name = (os.getenv("PROD_MONGO_DB_NAME") or mongo_connection.PROD_DB).strip()
        current = get_db()
        if current.name == prod_name:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "Refusing: this server runs on the production database",
            )
        try:
            prod = current.client[prod_name]
            names = sorted(prod.list_collection_names())
            if not names:
                raise RuntimeError("production database has no collections")
            counts = _copy_database(prod, current, names)
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(
                status.HTTP_502_BAD_GATEWAY, f"Overwrite failed: {exc}"
            ) from exc
        for doc in (User, Session, Deck, Card, CardState, Feedback, Review, Media):
            try:
                doc.ensure_indexes()
            except Exception:
                pass
        return {
            "overwritten": True,
            "from": prod_name,
            "to": current.name,
            "collections": counts,
            "relogin_required": True,
        }

    @app.get("/media/{sha}")
    def serve_media(sha: str):
        item = Media.objects(sha256=sha).first()
        if item is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Media not found")
        return Response(content=bytes(item.data), media_type=item.content_type)

    @app.get("/", response_class=HTMLResponse)
    def index():
        client_index = CLIENT_DIST / "index.html"
        if client_index.is_file():
            return client_index.read_text()
        return (STATIC_DIR / "index.html").read_text()

    if (CLIENT_DIST / "assets").is_dir():
        app.mount(
            "/assets", StaticFiles(directory=CLIENT_DIST / "assets"), name="assets"
        )
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    if _MCP_ENABLED:
        from mcp.server.auth.routes import create_auth_routes
        from mcp.server.auth.settings import (
            ClientRegistrationOptions,
            RevocationOptions,
        )
        from pydantic import AnyHttpUrl, TypeAdapter

        from .mcp_oauth_provider import SmartholeOAuthProvider
        from .mcp_oauth_routes import router as mcp_oauth_router
        from .mcp_server import MCP_ISSUER_URL as _MCP_ISSUER_URL
        from .mcp_server import MCP_RESOURCE_URL as _MCP_RESOURCE_URL
        from .mcp_server import MCP_SCOPES as _MCP_SCOPES

        _mcp_oauth_provider = SmartholeOAuthProvider(
            resource_url=_MCP_RESOURCE_URL, allowed_scopes=list(_MCP_SCOPES)
        )
        _mcp_issuer = str(TypeAdapter(AnyHttpUrl).validate_python(_MCP_ISSUER_URL))
        for _auth_route in create_auth_routes(
            _mcp_oauth_provider,
            issuer_url=TypeAdapter(AnyHttpUrl).validate_python(_mcp_issuer),
            client_registration_options=ClientRegistrationOptions(
                enabled=True,
                valid_scopes=list(_MCP_SCOPES),
                default_scopes=list(_MCP_SCOPES),
            ),
            revocation_options=RevocationOptions(enabled=True),
        ):
            app.router.routes.append(_auth_route)
        app.include_router(mcp_oauth_router)

        app.mount("/mcp", _mcp_dispatch)

        @app.get("/.well-known/oauth-protected-resource/mcp")
        def mcp_protected_resource_metadata():
            """RFC 9728 metadata so OAuth clients can discover the AS."""
            base = os.getenv(
                "MCP_PUBLIC_BASE_URL", "https://smarthole.cathalanddad.com"
            )
            return {
                "resource": f"{base.rstrip('/')}/mcp",
                "authorization_servers": [_mcp_issuer],
                "scopes_supported": list(_MCP_SCOPES),
                "bearer_methods_supported": ["header"],
            }

    return app


def _session_response(
    session_id: str, payload: dict, status_code: int = 200
) -> Response:
    import json

    resp = Response(
        content=json.dumps(payload),
        media_type="application/json",
        status_code=status_code,
    )
    resp.set_cookie(
        SESSION_COOKIE,
        session_id,
        max_age=SESSION_DAYS * 86400,
        httponly=True,
        samesite="lax",
    )
    return resp


def _store_media(media: dict[str, bytes]) -> dict[str, str]:
    mapping = {}
    for filename, blob in media.items():
        sha = hashlib.sha256(blob).hexdigest()
        if Media.objects(sha256=sha).first() is None:
            ctype, _ = mimetypes.guess_type(filename)
            Media(
                sha256=sha,
                filename=filename,
                content_type=ctype or "application/octet-stream",
                data=blob,
            ).save()
        mapping[filename] = f"/media/{sha}"
    return mapping


def _day_start() -> datetime:
    return utcnow().replace(hour=0, minute=0, second=0, microsecond=0)


def _retention_table(user: User) -> list[dict]:
    """True retention by interval bucket (Anki-style young/mature split).

    Interval is the assigned gap (next_due - reviewed_at): under a day is
    still learning, 1-20 days is young, 21+ days is mature. A grade above
    Again counts as recalled.
    """
    buckets: dict[str, dict[str, int]] = {
        "learning": {"reviews": 0, "correct": 0},
        "young": {"reviews": 0, "correct": 0},
        "mature": {"reviews": 0, "correct": 0},
    }
    for review in Review.objects(user=user).only(
        "rating", "reviewed_at", "next_due"
    ):
        if review.reviewed_at is None or review.next_due is None:
            continue
        interval_days = (
            fsrs_service.ensure_aware(review.next_due)
            - fsrs_service.ensure_aware(review.reviewed_at)
        ).days
        bucket = (
            "learning" if interval_days < 1 else "young" if interval_days < 21 else "mature"
        )
        buckets[bucket]["reviews"] += 1
        if (review.rating or 1) > 1:
            buckets[bucket]["correct"] += 1
    table = []
    for bucket, counts in buckets.items():
        reviews, correct = counts["reviews"], counts["correct"]
        table.append(
            {
                "bucket": bucket,
                "reviews": reviews,
                "correct": correct,
                "rate": round(100 * correct / reviews, 1) if reviews else None,
            }
        )
    return table


def _copy_database(source, target, names: list[str]) -> dict[str, int]:
    """Replace target's collections with source's documents.

    ``names`` must already be listed (so an unreachable/empty source fails
    before anything is dropped). System collections are never copied.
    Returns per-collection document counts.
    """
    counts = {}
    for name in names:
        if name.startswith("system."):
            continue
        docs = list(source[name].find({}))
        target[name].drop()
        if docs:
            target[name].insert_many(docs)
        counts[name] = len(docs)
    return counts


def _git_sha() -> str | None:
    """Short HEAD sha of this checkout, or None when unavailable."""
    import subprocess

    try:
        repo = Path(__file__).resolve().parents[2]
        out = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        sha = (out.stdout or "").strip()
        return sha or None
    except Exception:
        return None


def _export_apkg(decks, out_path: str) -> None:
    """Write the given decks' non-deleted cards to an .apkg file.

    Uses Anki's own backend (same package the importer uses) so the file
    re-imports cleanly: one Basic note per card, Front/Back as stored HTML,
    minus the Anki ``{{FrontSide}}`` echo at the start of the answer side.
    """
    from anki.collection import Collection, ExportAnkiPackageOptions

    workdir = Path(tempfile.mkdtemp(prefix="smarthole-export-col-"))
    col = Collection(str(workdir / "export.anki2"))
    try:
        basic = col.models.by_name("Basic")
        if basic is None:
            raise RuntimeError("Fresh Anki collection has no Basic notetype")
        for deck in decks:
            did = col.decks.id(deck.name)
            for card in Card.objects(deck=deck, deleted__ne=True):
                note = col.new_note(basic)
                note["Front"] = card.front_html or ""
                note["Back"] = strip_front_echo(
                    card.front_html or "", card.back_html or ""
                )
                col.add_note(note, did)
        options = ExportAnkiPackageOptions(
            with_scheduling=False, with_deck_configs=False, with_media=False
        )
        col.export_anki_package(out_path=out_path, options=options, limit=None)
    finally:
        try:
            col.close()
        except Exception:
            pass
        shutil.rmtree(workdir, ignore_errors=True)


def _active_cards(user: User, deck: Deck | None) -> list:
    """Active (non-suspended, non-deleted) card ids, scoped to one deck.

    Ids only: full Card documents carry HTML and embedding vectors, which
    dwarf what the review queue needs to pick the next card.
    """
    if deck is not None:
        query = Card.objects(deck=deck, suspended=False, deleted__ne=True)
    else:
        deck_ids = [d.id for d in Deck.objects(owner=user)]
        query = (
            Card.objects(deck__in=deck_ids, suspended=False, deleted__ne=True)
            if deck_ids
            else None
        )
    return list(query.values_list("id")) if query is not None else []


def _deck_new_limit(deck: Deck) -> int:
    """Effective daily new-card budget for one deck (override or default)."""
    if deck.new_cards_per_day:
        return deck.new_cards_per_day
    return fsrs_service.NEW_CARDS_PER_DAY


def _deck_new_order(deck: Deck) -> str:
    if (deck.new_order or "") == "newest":
        return "newest"
    return "position"


def _new_budget(user: User, deck: Deck | None = None) -> int:
    """Remaining daily new-card budget: per-deck, or summed across decks."""
    day_start = _day_start()
    if deck is not None:
        card_ids = list(
            Card.objects(deck=deck, deleted__ne=True).values_list("id")
        )
        introduced = (
            CardState.objects(
                user=user, card__in=card_ids, introduced_at__gte=day_start
            ).count()
            if card_ids
            else 0
        )
        return max(0, _deck_new_limit(deck) - introduced)
    total = 0
    for other in Deck.objects(owner=user):
        total += _new_budget(user, other)
    return total


def _new_queue(
    user: User, cards: dict, count: int, deck: Deck | None = None
) -> list[CardState]:
    """Unseen cards capped by the remaining daily budget.

    Deck position order is the default; a deck set to "newest" serves the
    most recently created cards first.
    """
    budget = _new_budget(user, deck)
    if count <= 0 or budget <= 0 or not cards:
        return []
    take = min(count, budget)
    if deck is not None and _deck_new_order(deck) == "newest":
        states = list(
            CardState.objects(
                user=user, card__in=list(cards), reps=0, due__lte=utcnow()
            ).limit(5000)
        )
        created = {
            c.id: fsrs_service.ensure_aware(c.created_at)
            for c in Card.objects(id__in=[s.card.id for s in states]).only(
                "created_at"
            )
        }
        fallback = datetime.min.replace(tzinfo=UTC)
        states.sort(
            key=lambda s: created.get(s.card.id) or fallback,
            reverse=True,
        )
        return states[:take]
    return list(
        CardState.objects(user=user, card__in=list(cards), reps=0, due__lte=utcnow())
        .order_by("new_position", "id")
        .limit(take)
    )


def _paged_states_by_card_field(
    user: User,
    cards_query,
    card_ids: list,
    field: str,
    direction: str,
    skip: int,
    limit: int,
) -> tuple[list[CardState], int]:
    """One page of states ordered by a Card field, nulls always last.

    Only (id, field) pairs are loaded for the whole deck — never the full
    Card documents — then the page's states are fetched in that order.
    """
    reverse = direction == "desc"
    pairs = list(cards_query.values_list("id", field))
    present = [(cid, val) for cid, val in pairs if val is not None]
    missing = [cid for cid, val in pairs if val is None]
    present.sort(key=lambda p: p[1], reverse=reverse)
    ordered_ids = [cid for cid, _ in present] + missing
    total = CardState.objects(user=user, card__in=card_ids).count() if card_ids else 0
    page_ids = ordered_ids[skip : skip + limit]
    by_card = {}
    if page_ids:
        for s in CardState.objects(user=user, card__in=page_ids):
            by_card[s.card.id] = s
    return [by_card[pid] for pid in page_ids if pid in by_card], total


def _paged_states(
    user: User, card_ids: list, sort: str, direction: str, skip: int, limit: int
) -> list[CardState]:
    """One page of states, sorted server-side with nulls always last."""
    field = "due" if sort == "due" else "last_review"
    prefix = "-" if direction == "desc" else ""
    present_query = {"user": user, "card__in": card_ids, f"{field}__ne": None}
    page = list(
        CardState.objects(**present_query)
        .order_by(f"{prefix}{field}")
        .skip(skip)
        .limit(limit)
    )
    if len(page) < limit:
        # First pages never need this count: nothing was skipped, so the
        # null-valued tail starts at offset 0.
        null_skip = 0
        if skip > 0:
            total_present = CardState.objects(**present_query).count()
            null_skip = max(0, skip - total_present)
        null_query = {"user": user, "card__in": card_ids, field: None}
        page += list(
            CardState.objects(**null_query)
            .order_by("id")
            .skip(null_skip)
            .limit(limit - len(page))
        )
    return page


def _review_due_count(user: User) -> int:
    card_ids = _active_cards(user, None)
    if not card_ids:
        return 0
    return CardState.objects(
        user=user, card__in=card_ids, reps__gt=0, due__lte=utcnow()
    ).count()


def plain_text(html: str, limit: int = 120) -> str:
    """Card HTML as truncated plain text for table display."""
    import html as html_module
    from html.parser import HTMLParser

    class _Text(HTMLParser):
        blocks = {"p", "div", "br", "li", "tr", "hr", "h1", "h2", "h3"}

        def __init__(self):
            super().__init__()
            self.parts: list[str] = []

        def handle_data(self, data: str):
            self.parts.append(data)

        def handle_endtag(self, tag: str):
            if tag in self.blocks:
                self.parts.append(" ")

    parser = _Text()
    parser.feed(html or "")
    text = html_module.unescape(" ".join("".join(parser.parts).split()))
    if len(text) > limit:
        return text[:limit] + "…"
    return text


_FRONT_ECHO_RE = re.compile(r"\s*<hr\b[^>]*>", re.IGNORECASE)


def strip_front_echo(front_html: str, back_html: str) -> str:
    """Drop the Anki ``{{FrontSide}}`` echo at the start of the answer side.

    Answer templates are usually ``{{FrontSide}}<hr>{{Back}}``, so the stored
    answer begins with a copy of the question. The question is already on
    screen in review mode, so strip that prefix (question + the <hr>) and
    return just the answer. Anything else is returned untouched — in
    particular an answer that merely starts with the same words but has no
    <hr> separator is left alone.
    """
    if not front_html or not back_html:
        return back_html
    if not back_html.startswith(front_html):
        return back_html
    rest = back_html[len(front_html):]
    match = _FRONT_ECHO_RE.match(rest)
    if not match:
        return back_html
    return rest[match.end():]


def _scheduler_fields(state: CardState) -> dict:
    """Scheduler inputs for one card's state (also the preview basis)."""
    return {
        "fsrs_card_id": state.fsrs_card_id,
        "state": state.state,
        "step": state.step,
        "stability": state.stability,
        "difficulty": state.difficulty,
        "due": state.due,
        "last_review": state.last_review,
        "reps": state.reps,
        "lapses": state.lapses,
    }


def _preview_intervals(
    state: CardState, now: datetime, scheduler=None
) -> dict:
    """Next-due preview per rating, so the UI can label the grade buttons."""
    current = _scheduler_fields(state)
    previews = {}
    for rating in (1, 2, 3, 4):
        try:
            previews[str(rating)] = fsrs_service.apply_rating(
                current, rating, now, scheduler=scheduler
            )["due"].isoformat()
        except Exception:
            continue
    return previews


def _present_state(state: CardState, scheduler=None) -> dict:
    """Review payload: card HTML plus full scheduling/metadata for debugging."""
    card = state.card
    return {
        "card_id": str(card.id),
        "deck_id": str(card.deck.id),
        "deck_name": card.deck.name,
        "front_html": card.front_html,
        "back_html": strip_front_echo(card.front_html, card.back_html),
        "tags": list(card.tags or []),
        "due": state.due.isoformat(),
        "state": state.state,
        "reps": state.reps,
        "created_at": card.created_at.isoformat() if card.created_at else None,
        "intervals": _preview_intervals(state, utcnow(), scheduler),
        "meta": {
            "card_id": str(card.id),
            "deck_id": str(card.deck.id),
            "deck_name": card.deck.name,
            "created_at": card.created_at.isoformat() if card.created_at else None,
            "suspended": bool(card.suspended),
            "deleted": bool(card.deleted),
            "deleted_at": card.deleted_at.isoformat() if card.deleted_at else None,
            "new_position": card.new_position,
            "anki_nid": card.anki_nid,
            "anki_ord": card.anki_ord,
            "anki_guid": card.anki_guid,
            "due": state.due.isoformat() if state.due else None,
            "last_review": state.last_review.isoformat()
            if state.last_review
            else None,
            "state": state.state,
            "step": state.step,
            "stability": state.stability,
            "difficulty": state.difficulty,
            "reps": state.reps,
            "lapses": state.lapses,
            "introduced_at": state.introduced_at.isoformat()
            if state.introduced_at
            else None,
        },
    }


app = create_app()
