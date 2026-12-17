import json
import streamlit as st
from sqlalchemy.orm import Session

from app.config.settings import settings
from app.models.base import utcnow_naive
from app.models.notification import Notification
from app.notifications.notification_service import MAX_SEND_ATTEMPTS
from app.dashboard.utils import _to_display_tz, render_updater_status_banner

# Alerts the updater can raise - icons only, matching is by stored type.
_TYPE_ICONS = {
    "price": "💹",
    "technical": "📊",
    "news": "📰",
    "dividend": "💰",
    "portfolio": "💼",
    "ipo": "🚀",
    "sens": "📢",
    "system": "🔧",
}

_TYPE_LABELS = {
    "sens": "SENS", "price": "Price", "technical": "Technical", "news": "News",
    "dividend": "Dividend", "portfolio": "Portfolio", "ipo": "IPO", "system": "System",
}
# SENS alerts that may need a decision (offers, delisting, circulars...) are
# titled this way by services/holding_sens.py - they're pinned on top.
ACTION_PREFIX = "Action may be needed"

_PAGE_SIZE = 50


def _group_repeats(rows: list) -> list[tuple]:
    """Collapse repeats of the same alert into (newest, [older...]) groups.

    "Data source failing: EasyEquities" daily and "Suspicious price
    rejected: ORN" every run filled the page with copies of one issue
    (Dec 2026). Keyed on (type, title, symbol); `rows` are newest first, so
    each group's head is its newest row and group order follows it.
    """
    groups: dict = {}
    for n in rows:
        key = (n.type, n.title, n.stock_symbol)
        if key in groups:
            groups[key][1].append(n)
        else:
            groups[key] = (n, [])
    return list(groups.values())


def _action_needed(n) -> bool:
    return (n.title or "").startswith(ACTION_PREFIX)


def show_notifications(db: Session):
    """Display the notifications page: alerts raised by the updater."""
    st.header("🔔 Notifications")
    st.caption("Alerts raised by the updater - SENS for your shares, prices, technicals, IPOs and system notices.")
    render_updater_status_banner(db)

    # Button/rerun feedback (mark-shown-as-read below).
    flash = st.session_state.pop("notifications_flash", None)
    if flash:
        level, message = flash
        getattr(st, level)(message)

    if not settings.notification_enabled:
        st.warning(
            "External delivery is disabled (NOTIFICATION_ENABLED=false). Alerts still "
            "appear here, but nothing is emailed or pushed. Set NOTIFICATION_ENABLED=true "
            "and configure a channel (email/ntfy/Discord/Telegram) in .env to enable delivery."
        )

    # Type list - 17 unread SENS mixed routine notices (director dealings,
    # interest payments) with the two that needed a decision (Nov 2026).
    types_present = [t for (t,) in db.query(Notification.type).distinct().all() if t]
    type_options = sorted(types_present, key=lambda t: list(_TYPE_LABELS).index(t) if t in _TYPE_LABELS else 99)

    # "Show types" defaults to everything AND auto-includes types that first
    # appear later: a stored include-list only knows the types that existed
    # when it was saved, so a first-ever ipo/sens alert used to be filtered
    # out without the user deselecting anything. _seen_options remembers the
    # options known at last check - a type the user unselected is in it (so
    # it stays unselected), a brand-new type is not (so it's appended).
    sel_key = "notifications_show_types"
    seen_key = "notifications_show_types_seen"
    stored_selection = st.session_state.get(sel_key)
    seen_options = st.session_state.get(seen_key) or []
    new_types = [t for t in type_options if t not in seen_options]
    if stored_selection is None:
        st.session_state[sel_key] = list(type_options)
    elif new_types:
        st.session_state[sel_key] = list(stored_selection) + new_types
    st.session_state[seen_key] = list(type_options)
    effective_selection = st.session_state[sel_key]

    unread_count = db.query(Notification).filter(Notification.is_read == False).count()

    col1, col2, col3 = st.columns([1, 1, 2])
    with col1:
        st.metric("Unread", unread_count)
    with col2:
        if st.button(
            "✅ Mark shown as read", disabled=unread_count == 0, key="mark_shown_read",
            help="Mark every unread notification matching the current filters "
                 "(Show + Show types) as read.",
        ):
            mark_query = db.query(Notification).filter(Notification.is_read == False)
            if set(effective_selection) != set(type_options):
                mark_query = mark_query.filter(Notification.type.in_(effective_selection))
            marked = mark_query.update({"is_read": True, "read_at": utcnow_naive()})
            db.commit()
            st.session_state["notifications_flash"] = (
                "success",
                f"Marked {marked} notification{'s' if marked != 1 else ''} as read.",
            )
            st.rerun()
    with col3:
        filter_choice = st.radio(
            "Show",
            ["Unread", "All"],
            horizontal=True,
            key="notifications_filter",
        )

    chosen_types = st.multiselect(
        "Show types",
        type_options,
        format_func=lambda t: f"{_TYPE_ICONS.get(t, '🔔')} {_TYPE_LABELS.get(t, t)}",
        key=sel_key,
        help="Unselect a type to hide it - brand new alert types show up automatically.",
    )
    types_filtered = set(chosen_types) != set(type_options)

    st.markdown("---")

    query = db.query(Notification)
    if filter_choice == "Unread":
        query = query.filter(Notification.is_read == False)
    if types_filtered:
        query = query.filter(Notification.type.in_(chosen_types))

    total = query.count()
    shown = st.session_state.get("notifications_limit") or _PAGE_SIZE
    notifications = (
        query.order_by(Notification.created_at.desc()).limit(shown).all()
    )

    # Decision-type alerts are fetched separately and always on top: they
    # used to be found inside the page slice, so an unread "Action may be
    # needed" older than the 50 most recent was invisible AND unreachable.
    pinned_query = db.query(Notification).filter(
        Notification.is_read == False,
        Notification.title.like(f"{ACTION_PREFIX}%"),
    )
    if types_filtered:
        pinned_query = pinned_query.filter(Notification.type.in_(chosen_types))
    pinned = pinned_query.order_by(Notification.created_at.desc()).all()

    if not notifications and not pinned:
        st.info("No notifications match." if filter_choice == "All" or types_filtered
                else "No unread notifications.")
        return

    pinned_ids = {n.id for n in pinned}
    rest = [n for n in notifications if n.id not in pinned_ids]
    if pinned:
        st.markdown(f"#### ⚠️ May need a decision ({len(pinned)})")
        for n in pinned:
            _render_notification(db, n)
        if rest:
            st.markdown("#### Everything else")

    for n, older in _group_repeats(rest):
        _render_notification(db, n, older)

    if total > shown:
        if st.button(
            f"📥 Load {min(_PAGE_SIZE, total - shown)} older "
            f"(showing {len(notifications)} of {total})",
            key="notifications_load_more",
        ):
            st.session_state["notifications_limit"] = shown + _PAGE_SIZE
            st.rerun()


def _render_notification(db: Session, n, older: list = ()) -> None:
    """One notification as an expander (decision-type ones open by default).

    `older` are earlier repeats of the same alert, shown as a count and
    marked read/unread together with it.
    """
    title = n.title or "Notification"
    direction = "📈" if "increase" in title.lower() else ("📉" if "decrease" in title.lower() else None)
    icon = direction or _TYPE_ICONS.get(n.type, "🔔")
    read_marker = "🔵" if not n.is_read else "⚪"
    when = _to_display_tz(n.created_at).strftime("%d %b %Y %H:%M") if n.created_at else ""
    symbol = f" · {n.stock_symbol}" if n.stock_symbol else ""
    group = [n, *older]
    repeats = ""
    if older:
        first = min((o.created_at for o in older if o.created_at), default=None)
        since = f" since {_to_display_tz(first).strftime('%d %b')}" if first else ""
        repeats = f" (×{len(group)}{since})"
    if any(not g.is_read for g in group):
        read_marker = "🔵"

    with st.expander(f"{read_marker} {icon} {title}{symbol}{repeats} — {when}", expanded=_action_needed(n) and not n.is_read):
        st.markdown(n.message or "")
        meta = [f"type: {n.type or 'unknown'}"]
        if n.is_sent:
            sent_when = _to_display_tz(n.sent_at).strftime("%d %b %H:%M") if n.sent_at else ""
            meta.append(f"sent via {n.delivery_channel or 'all'} at {sent_when}")
        elif (n.attempts or 0) > 0:
            # Past MAX_SEND_ATTEMPTS the delivery queue skips the row - say so
            # instead of showing what looks like a still-retrying failure.
            meta.append(
                f"send failed {n.attempts}x - gave up"
                if n.attempts >= MAX_SEND_ATTEMPTS
                else f"send failed {n.attempts}x"
            )
        else:
            meta.append("not sent yet")
        if n.is_read and n.read_at:
            meta.append(f"read {_to_display_tz(n.read_at).strftime('%d %b %H:%M')}")
        st.caption(" · ".join(meta))

        # Alert metadata (target/stop/current price, unit-conflict details)
        # lives in the JSON blob - show it, it was otherwise invisible.
        if n.meta_data:
            try:
                details = ", ".join(f"{k}: {v}" for k, v in json.loads(n.meta_data).items())
            except ValueError:
                details = n.meta_data
            st.caption(f"details: {details}")

        if any(not g.is_read for g in group):
            label = "Mark as read" if not older else f"Mark all {len(group)} as read"
            if st.button(label, key=f"mark_read_{n.id}"):
                now = utcnow_naive()
                for g in group:
                    if not g.is_read:
                        g.is_read = True
                        g.read_at = now
                db.commit()
                st.rerun()
        else:
            if st.button("Mark as unread", key=f"mark_unread_{n.id}"):
                n.is_read = False
                n.read_at = None
                db.commit()
                st.rerun()
