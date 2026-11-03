import unittest
from unittest.mock import patch

from services import analytics_service


class _FakeConnection:
    def __init__(self, rows):
        self.rows = rows
        self.closed = False
        self.query = None
        self.params = None

    def execute(self, query, params):
        self.query = query
        self.params = params
        return self

    def fetchall(self):
        return self.rows

    def close(self):
        self.closed = True


class DeadStockServiceTests(unittest.TestCase):
    def test_never_sold_query_excludes_services_and_checks_qualifying_sales(self):
        connection = _FakeConnection([
            {"id": 1, "name": "Alpha", "description": "", "category": "Oil"},
        ])

        with patch.object(analytics_service, "get_db", return_value=connection):
            rows = analytics_service.get_dead_stock()

        self.assertEqual(rows[0]["name"], "Alpha")
        self.assertIn("NOT EXISTS", connection.query)
        self.assertIn("<> 'SVC'", connection.query)
        self.assertIn("COALESCE(stock_totals.current_stock, 0) > 0", connection.query)
        self.assertEqual(connection.params, (list(analytics_service.DEMAND_OUT_REASONS),))
        self.assertTrue(connection.closed)

    def test_export_rows_apply_search_then_requested_limit(self):
        rows = [
            {"id": 1, "name": "Alpha Filter", "description": "", "category": "Oil"},
            {"id": 2, "name": "Beta Filter", "description": "", "category": "Oil"},
            {"id": 3, "name": "Gamma", "description": "", "category": "Tire"},
        ]

        with patch.object(analytics_service, "get_dead_stock", return_value=rows):
            exported = analytics_service.get_dead_stock_export_rows(
                search_query="filter",
                item_limit=1,
            )

        self.assertEqual([item["name"] for item in exported], ["Alpha Filter"])

    def test_page_search_includes_category_and_never_sold_status(self):
        rows = [
            {"id": 1, "name": "Alpha", "description": "", "category": "Oil"},
            {"id": 2, "name": "Beta", "description": "", "category": "Tire"},
        ]

        page = analytics_service.get_dead_stock_page(
            page=1,
            per_page=30,
            rows=rows,
            search_query="tire",
        )

        self.assertEqual(page["total_count"], 1)
        self.assertEqual(page["items"][0]["name"], "Beta")


if __name__ == "__main__":
    unittest.main()
