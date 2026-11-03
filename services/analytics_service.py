import copy
import time

from db.database import get_db
from services.inventory_service import (
    DEMAND_OUT_REASONS,
    attach_restock_recommendation,
    get_items_with_stock,
)

LOW_STOCK_CACHE_TTL_SECONDS = 20
_low_stock_cache = {}
LOW_STOCK_FILTER_DEFINITIONS = [
    {"key": "out_of_stock", "label": "Out of Stock"},
    {"key": "critical", "label": "Critical"},
    {"key": "reorder_soon", "label": "Reorder Soon"},
    {"key": "verify_restock", "label": "Verify / Restock"},
    {"key": "incoming_stock", "label": "Incoming Stock"},
    {"key": "watchlist", "label": "Watchlist"},
]
LOW_STOCK_FILTER_KEYS = {item["key"] for item in LOW_STOCK_FILTER_DEFINITIONS}


def _restock_status_rank(status):
    if status == "critical":
        return 0
    if status == "warning":
        return 1
    if status == "healthy":
        return 2
    return 3


def _restock_confidence_rank(confidence):
    if confidence == "high":
        return 0
    if confidence == "low":
        return 1
    return 2


def _low_stock_display_order_rank(item):
    if item.get("restock_basis") in {
        "recovering_manual_stock_history_review",
        "recovering_recent_variance_loss_zero_stock",
    }:
        return 2
    if item.get("incoming_po_covers_restock"):
        return 3
    if item.get("is_watchlist"):
        return 4
    if item.get("restock_status") == "critical":
        return 0
    if item.get("restock_status") == "warning":
        return 1
    return 5


def _copy_low_stock_rows(rows):
    return [dict(item) for item in (rows or [])]


def _compute_low_stock_items(include_watchlist=False):
    conn = get_db()
    try:
        item_rows = conn.execute("SELECT * FROM items").fetchall()
        stock_rows = get_items_with_stock()
        stock_map = {row["id"]: row["current_stock"] for row in stock_rows}

        rows = []
        for row in item_rows:
            item = dict(row)
            item["current_stock"] = stock_map.get(row["id"], 0)
            rows.append(item)

        attach_restock_recommendation(conn, rows, item_id_key="id", category_key="category", current_stock_key="current_stock")
        rows = [
            item for item in rows
            if item.get("should_restock") or (include_watchlist and item.get("is_watchlist"))
        ]
        rows.sort(
            key=lambda item: (
                _low_stock_display_order_rank(item),
                float(item.get("current_stock") or 0),
                _restock_confidence_rank(item.get("restock_confidence")),
                item.get("name") or "",
            )
        )
        return rows
    finally:
        conn.close()


def get_low_stock_items(*, include_watchlist=False, use_cache=True):
    cache_key = bool(include_watchlist)

    if use_cache:
        cached_entry = _low_stock_cache.get(cache_key)
        if cached_entry:
            cached_at = float(cached_entry.get("cached_at") or 0)
            if (time.monotonic() - cached_at) < LOW_STOCK_CACHE_TTL_SECONDS:
                return _copy_low_stock_rows(cached_entry.get("rows"))

    rows = _compute_low_stock_items(include_watchlist=include_watchlist)
    _low_stock_cache[cache_key] = {
        "cached_at": time.monotonic(),
        "rows": copy.deepcopy(rows),
    }
    return _copy_low_stock_rows(rows)

def get_dashboard_stats(start_date=None, end_date=None):
    conn = get_db()

    total_items = conn.execute(
        "SELECT COUNT(*) FROM items"
    ).fetchone()[0]

    total_stock = conn.execute("""
        SELECT COALESCE(SUM(
            CASE 
                WHEN transaction_type = 'IN' THEN quantity
                ELSE -quantity
            END
        ), 0)
        FROM inventory_transactions
    """).fetchone()[0]

    inventory_rows = conn.execute("SELECT * FROM items").fetchall()
    stock_rows = get_items_with_stock()
    stock_map = {row["id"]: row["current_stock"] for row in stock_rows}
    inventory_items = []
    for row in inventory_rows:
        item = dict(row)
        item["current_stock"] = stock_map.get(row["id"], 0)
        inventory_items.append(item)

    attach_restock_recommendation(conn, inventory_items, item_id_key="id", category_key="category", current_stock_key="current_stock")
    low_stock_count = sum(1 for item in inventory_items if item.get("should_restock"))

    top_item_params = []
    top_item_date_clause = "AND inventory_transactions.transaction_date >= (NOW() - INTERVAL '30 days')"
    if start_date and end_date:
        top_item_date_clause = "AND DATE(inventory_transactions.transaction_date) BETWEEN %s AND %s"
        top_item_params = [start_date, end_date]

    top_item = conn.execute(f"""
        SELECT items.name, SUM(inventory_transactions.quantity) AS total_sold
        FROM inventory_transactions
        JOIN items ON items.id = inventory_transactions.item_id
        WHERE inventory_transactions.transaction_type = 'OUT'
        AND inventory_transactions.change_reason = ANY(%s)
        {top_item_date_clause}
        GROUP BY items.id
        ORDER BY total_sold DESC
        LIMIT 1
    """, [list(DEMAND_OUT_REASONS), *top_item_params]).fetchone()

    items = conn.execute("SELECT id, name FROM items").fetchall()

    conn.close()

    return total_items, total_stock, low_stock_count, top_item, items

def get_dead_stock():
    """Return inventory items that have never had a qualifying sale.

    This list intentionally has its own definition.  The shared inventory history
    profile still uses 30/60/90-day movement windows for restock decisions, while
    this page is a catalogue-cleanup report for items that have never sold.
    """
    conn = get_db()
    try:
        rows = conn.execute(
            """
            SELECT
                items.id,
                items.name,
                items.description,
                items.category,
                COALESCE(stock_totals.current_stock, 0) AS current_stock,
                COALESCE(items.cost_per_piece, 0) AS cost_per_piece,
                ROUND(
                    COALESCE(stock_totals.current_stock, 0)
                    * COALESCE(items.cost_per_piece, 0),
                    2
                ) AS total_value
            FROM items
            LEFT JOIN (
                SELECT
                    item_id,
                    SUM(
                        CASE
                            WHEN transaction_type = 'IN' THEN quantity
                            WHEN transaction_type = 'OUT' THEN -quantity
                            ELSE 0
                        END
                    ) AS current_stock
                FROM inventory_transactions
                GROUP BY item_id
            ) AS stock_totals ON stock_totals.item_id = items.id
            WHERE UPPER(TRIM(COALESCE(items.category, ''))) <> 'SVC'
              AND NOT EXISTS (
                  SELECT 1
                  FROM inventory_transactions
                  WHERE inventory_transactions.item_id = items.id
                    AND inventory_transactions.transaction_type = 'OUT'
                    AND inventory_transactions.change_reason = ANY(%s)
              )
            ORDER BY
                CASE WHEN COALESCE(stock_totals.current_stock, 0) > 0 THEN 0 ELSE 1 END ASC,
                LOWER(TRIM(items.name)) ASC,
                items.id ASC
            """,
            (list(DEMAND_OUT_REASONS),),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def _matches_dead_stock_search(item, search_query):
    normalized_query = str(search_query or "").strip().lower()
    if not normalized_query:
        return True

    searchable_values = [
        item.get("name"),
        item.get("description"),
        item.get("category"),
    ]
    searchable_text = " ".join(str(value or "") for value in searchable_values).lower()

    searchable_text += " never sold"

    return all(word in searchable_text for word in normalized_query.split())


def get_dead_stock_page(page=1, per_page=30, *, rows=None, search_query=None):
    try:
        safe_page = max(1, int(page or 1))
    except (TypeError, ValueError):
        safe_page = 1

    try:
        safe_per_page = max(1, min(int(per_page or 30), 200))
    except (TypeError, ValueError):
        safe_per_page = 30

    source_rows = rows if rows is not None else get_dead_stock()
    query_value = str(search_query or "").strip()
    if query_value:
        source_rows = [item for item in source_rows if _matches_dead_stock_search(item, query_value)]

    total_count = len(source_rows)
    total_pages = max(1, (total_count + safe_per_page - 1) // safe_per_page)
    safe_page = min(safe_page, total_pages)

    start_index = (safe_page - 1) * safe_per_page
    end_index = start_index + safe_per_page

    return {
        "items": source_rows[start_index:end_index],
        "page": safe_page,
        "per_page": safe_per_page,
        "total_count": total_count,
        "total_pages": total_pages,
        "has_prev": safe_page > 1,
        "has_next": safe_page < total_pages,
        "prev_page": safe_page - 1,
        "next_page": safe_page + 1,
        "start_index": start_index + 1 if total_count else 0,
        "end_index": min(end_index, total_count),
    }


def get_dead_stock_export_rows(*, search_query=None, item_limit=None):
    """Return every matching never-sold item, optionally limited for an export."""
    rows = get_dead_stock()
    query_value = str(search_query or "").strip()
    if query_value:
        rows = [item for item in rows if _matches_dead_stock_search(item, query_value)]

    if item_limit is not None:
        rows = rows[:item_limit]

    return rows


def _matches_low_stock_search(item, search_query):
    normalized_query = str(search_query or "").strip().lower()
    if not normalized_query:
        return True

    searchable_values = [
        item.get("name"),
        item.get("description"),
        item.get("category"),
        item.get("restock_status"),
        item.get("restock_basis"),
    ]
    searchable_text = " ".join(str(value or "") for value in searchable_values).lower()

    if item.get("is_watchlist"):
        searchable_text += " watchlist learning"
    if item.get("incoming_po_covers_restock"):
        searchable_text += " incoming stock"
    if item.get("restock_status") == "critical":
        searchable_text += " critical out of stock"
    if item.get("restock_status") == "warning":
        searchable_text += " reorder soon"
    if item.get("restock_status") == "healthy":
        searchable_text += " healthy"

    return all(word in searchable_text for word in normalized_query.split())


def _matches_low_stock_filter(item, status_filter):
    is_review_item = item.get("restock_basis") in {
        "recovering_manual_stock_history_review",
        "recovering_recent_variance_loss_zero_stock",
    }

    if status_filter == "out_of_stock":
        return (
            item.get("restock_status") == "critical"
            and float(item.get("current_stock") or 0) <= 0
            and not item.get("is_watchlist")
            and not item.get("incoming_po_covers_restock")
            and not is_review_item
        )
    if status_filter == "watchlist":
        return bool(item.get("is_watchlist")) and not item.get("incoming_po_covers_restock")
    if status_filter == "verify_restock":
        return is_review_item
    if status_filter == "incoming_stock":
        return bool(item.get("incoming_po_covers_restock"))
    if status_filter == "critical":
        return (
            item.get("restock_status") == "critical"
            and float(item.get("current_stock") or 0) > 0
            and not item.get("is_watchlist")
            and not item.get("incoming_po_covers_restock")
            and not is_review_item
        )
    if status_filter == "reorder_soon":
        return (
            item.get("restock_status") == "warning"
            and not item.get("is_watchlist")
            and not item.get("incoming_po_covers_restock")
            and not is_review_item
        )
    return True


def _normalize_low_stock_filter(status_filter):
    normalized_filter = str(status_filter or "").strip().lower()
    if normalized_filter in LOW_STOCK_FILTER_KEYS:
        return normalized_filter
    return ""


def get_low_stock_filter_chips(rows=None, *, search_query=None, active_filter=None):
    source_rows = rows if rows is not None else get_low_stock_items(include_watchlist=True)
    query_value = str(search_query or "").strip()
    if query_value:
        source_rows = [item for item in source_rows if _matches_low_stock_search(item, query_value)]

    normalized_active_filter = _normalize_low_stock_filter(active_filter)
    chips = []
    for filter_definition in LOW_STOCK_FILTER_DEFINITIONS:
        filter_key = filter_definition["key"]
        chips.append(
            {
                **filter_definition,
                "count": sum(1 for item in source_rows if _matches_low_stock_filter(item, filter_key)),
                "active": filter_key == normalized_active_filter,
            }
        )
    return chips


def get_low_stock_export_rows(*, include_watchlist=True, rows=None, search_query=None, status_filter=None):
    source_rows = rows if rows is not None else get_low_stock_items(include_watchlist=include_watchlist)
    query_value = str(search_query or "").strip()
    if query_value:
        source_rows = [item for item in source_rows if _matches_low_stock_search(item, query_value)]
    normalized_status_filter = _normalize_low_stock_filter(status_filter)
    if normalized_status_filter:
        source_rows = [item for item in source_rows if _matches_low_stock_filter(item, normalized_status_filter)]
    return _copy_low_stock_rows(source_rows)


def get_low_stock_page(page=1, per_page=75, *, include_watchlist=False, rows=None, search_query=None, status_filter=None):
    try:
        safe_page = max(1, int(page or 1))
    except (TypeError, ValueError):
        safe_page = 1

    try:
        safe_per_page = max(1, min(int(per_page or 75), 200))
    except (TypeError, ValueError):
        safe_per_page = 75

    source_rows = rows if rows is not None else get_low_stock_items(include_watchlist=include_watchlist)
    query_value = str(search_query or "").strip()
    if query_value:
        source_rows = [item for item in source_rows if _matches_low_stock_search(item, query_value)]
    normalized_status_filter = _normalize_low_stock_filter(status_filter)
    if normalized_status_filter:
        source_rows = [item for item in source_rows if _matches_low_stock_filter(item, normalized_status_filter)]

    total_count = len(source_rows)
    total_pages = max(1, (total_count + safe_per_page - 1) // safe_per_page)
    safe_page = min(safe_page, total_pages)

    start_index = (safe_page - 1) * safe_per_page
    end_index = start_index + safe_per_page

    return {
        "items": source_rows[start_index:end_index],
        "page": safe_page,
        "per_page": safe_per_page,
        "total_count": total_count,
        "total_pages": total_pages,
        "has_prev": safe_page > 1,
        "has_next": safe_page < total_pages,
        "prev_page": safe_page - 1,
        "next_page": safe_page + 1,
        "start_index": start_index + 1 if total_count else 0,
        "end_index": min(end_index, total_count),
    }


def get_low_stock_page_for_item(item_id, per_page=75, *, include_watchlist=False, rows=None):
    try:
        target_item_id = int(item_id)
    except (TypeError, ValueError):
        target_item_id = 0

    if target_item_id <= 0:
        return None

    try:
        safe_per_page = max(1, min(int(per_page or 75), 200))
    except (TypeError, ValueError):
        safe_per_page = 75

    source_rows = rows if rows is not None else get_low_stock_items(include_watchlist=include_watchlist)
    for index, item in enumerate(source_rows):
        try:
            current_item_id = int(item.get("id") or 0)
        except (TypeError, ValueError):
            current_item_id = 0
        if current_item_id == target_item_id:
            return (index // safe_per_page) + 1

    return None


def get_low_stock_summary(limit=8, *, rows=None):
    source_rows = rows if rows is not None else get_low_stock_items(include_watchlist=False)
    source_rows = [
        item for item in source_rows
        if not item.get("hide_from_low_stock_notifications")
    ]

    try:
        safe_limit = max(1, min(int(limit or 8), 50))
    except (TypeError, ValueError):
        safe_limit = 8

    critical_count = sum(1 for item in source_rows if item.get("restock_status") == "critical")
    warning_count = sum(1 for item in source_rows if item.get("restock_status") == "warning")

    summary_items = []
    for item in source_rows[:safe_limit]:
        summary_items.append(
            {
                "id": item.get("id"),
                "name": item.get("name") or "Item",
                "current_stock": float(item.get("current_stock") or 0),
                "suggested_restock_point": int(item.get("suggested_restock_point") or 0),
                "restock_status": item.get("restock_status") or "warning",
                "restock_basis": item.get("restock_basis") or "",
            }
        )

    return {
        "total_count": len(source_rows),
        "critical_count": critical_count,
        "warning_count": warning_count,
        "items": summary_items,
    }


def get_restock_debug_items(offset=0, limit=None):
    conn = get_db()
    item_rows = conn.execute("SELECT * FROM items").fetchall()
    stock_rows = get_items_with_stock()
    stock_map = {row["id"]: row["current_stock"] for row in stock_rows}

    rows = []
    for row in item_rows:
        item = dict(row)
        item["current_stock"] = stock_map.get(row["id"], 0)
        rows.append(item)

    attach_restock_recommendation(conn, rows, item_id_key="id", category_key="category", current_stock_key="current_stock")
    rows.sort(
        key=lambda item: (
            0 if item.get("should_restock") else 1,
            _restock_status_rank(item.get("restock_status")),
            str(item.get("history_status") or ""),
            float(item.get("current_stock") or 0),
            item.get("name") or "",
        )
    )
    total_count = len(rows)
    if offset:
        rows = rows[offset:]
    if limit is not None:
        rows = rows[:limit]
    conn.close()
    return {"items": rows, "total_count": total_count}

