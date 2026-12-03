import asyncio
import unittest
from io import BytesIO
from unittest.mock import patch

import pandas as pd
from fastapi import Request
from fastapi import UploadFile
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base
from app.models.inventory import Inventory
from app.models.inventory_movement import InventoryMovement
from app.models.inventory_lot import InventoryLot
from app.models.stock import Stock
from app.models.stock_lot import StockLot
from app.models.stock_movement import StockMovement
from app.routers.inventory import (
    InventoryMovementRequest,
    inventory_mobile_history,
    inventory_mobile_duplicate_check,
    inventory_mobile_items,
    inventory_lot_register,
    upload_inventory_lot_excel,
    inventory_move_in,
    inventory_move_out,
    update_inventory_field,
)
from app.routers.stock import update_qty as update_stock_qty, upload_stock_lot_excel


def request_with_session():
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/inventory/mobile/items",
            "headers": [],
            "session": {"user": "mobile-user"},
        }
    )


class InventoryMobileApiTests(unittest.TestCase):
    def setUp(self):
        engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(
            engine,
            tables=[
                Inventory.__table__, InventoryMovement.__table__, InventoryLot.__table__,
                Stock.__table__, StockMovement.__table__, StockLot.__table__,
            ],
        )
        self.db = sessionmaker(bind=engine)()
        self.item = Inventory(
            item_code="ITEM-001",
            item_name="테스트 품목",
            category="원자재",
            warehouse_type="창고재고",
            lot="LOT-01",
            grade="A",
            rev="R1",
            qty=10,
        )
        self.db.add(self.item)
        self.db.commit()

    def tearDown(self):
        self.db.close()

    def test_movement_request_rejects_zero_or_empty_values(self):
        with self.assertRaises(ValidationError):
            InventoryMovementRequest(ids=[], qty=1)
        with self.assertRaises(ValidationError):
            InventoryMovementRequest(ids=[self.item.id], qty=0)

    def test_unchanged_manual_quantity_does_not_create_movement(self):
        operation = update_inventory_field(
            request_with_session(),
            {"id": self.item.id, "field": "qty", "value": "10"},
            self.db,
        )
        with self.assertRaises(StopIteration) as completed:
            operation.send(None)
        result = completed.exception.value

        self.assertEqual(result.status_code, 200)
        self.assertEqual(self.db.query(InventoryMovement).count(), 0)
        self.assertEqual(self.db.get(Inventory, self.item.id).qty, 10)

    def test_mobile_item_search_returns_inventory_id_and_fields(self):
        result = inventory_mobile_items(
            request_with_session(),
            item_code="ITEM-001",
            lot="LOT-01",
            grade="",
            warehouse_type="창고재고",
            keyword="",
            limit=50,
            db=self.db,
        )

        self.assertEqual(result["status"], "success")
        self.assertEqual(result["user"], "mobile-user")
        self.assertEqual(result["items"][0]["id"], self.item.id)
        self.assertEqual(result["items"][0]["qty"], 10)

    def test_mobile_history_only_returns_current_users_recent_movements(self):
        self.db.add_all([
            InventoryMovement(
                item_code="ITEM-001", item_name="테스트 품목", warehouse_type="창고재고",
                movement_type="IN", qty=3, user="mobile-user", lot="LOT-A", source="앱 입고",
            ),
            InventoryMovement(
                item_code="ITEM-002", item_name="다른 사용자 품목", warehouse_type="창고재고",
                movement_type="OUT", qty=1, user="other-user", lot="LOT-B",
            ),
        ])
        self.db.commit()

        result = inventory_mobile_history(request_with_session(), movement_type="", limit=50, db=self.db)

        self.assertEqual(result["status"], "success")
        self.assertEqual(len(result["items"]), 1)
        self.assertEqual(result["items"][0]["item_code"], "ITEM-001")
        self.assertEqual(result["items"][0]["lot"], "LOT-A")
        self.assertTrue(result["items"][0]["created_at"])

    def test_duplicate_check_warns_for_same_recent_operation(self):
        self.db.add(InventoryMovement(
            item_code="ITEM-001", item_name="테스트 품목", warehouse_type="창고재고",
            movement_type="OUT", qty=2, user="mobile-user", lot="LOT-01",
        ))
        self.db.commit()

        result = asyncio.run(inventory_mobile_duplicate_check(
            request_with_session(),
            {"inventory_id": self.item.id, "qty": 2, "movement_type": "OUT", "lot": "LOT-01"},
            self.db,
        ))

        self.assertTrue(result["duplicate"])
        self.assertTrue(result["previous_at"])

    @patch("app.routers.inventory.save_log")
    def test_move_in_and_out_update_stock_and_history(self, _save_log):
        asyncio.run(
            inventory_move_in(
                request_with_session(),
                {
                    "ids": [self.item.id],
                    "qty": 3,
                    "remark": "APK",
                    "lot": "LOT-QR-01",
                    "inspector": "홍길동",
                    "first_received_date": "2026/10/02",
                },
                self.db,
            )
        )
        self.db.refresh(self.item)
        self.assertEqual(self.item.qty, 13)
        inbound_history = self.db.query(InventoryMovement).first()
        self.assertEqual(inbound_history.item_name, "테스트 품목")
        self.assertEqual(inbound_history.lot, "LOT-QR-01")
        self.assertEqual(inbound_history.inspector, "홍길동")
        self.assertEqual(inbound_history.first_received_date.isoformat(), "2026-10-02")
        self.assertEqual(self.item.lot, "LOT-01")
        lot_stock = self.db.query(InventoryLot).filter_by(inventory_id=self.item.id, lot="LOT-QR-01").one()
        self.assertEqual(lot_stock.qty, 3)

        asyncio.run(
            inventory_move_out(
                request_with_session(),
                {"ids": [self.item.id], "qty": 2, "remark": "APK"},
                self.db,
            )
        )
        self.db.refresh(self.item)
        self.assertEqual(self.item.qty, 11)
        self.assertEqual(self.db.query(InventoryMovement).count(), 2)

    @patch("app.routers.inventory.save_log")
    def test_lot_register_with_quantity_increases_lot_and_total_stock(self, _save_log):
        response = asyncio.run(
            inventory_lot_register(
                request_with_session(),
                {
                    "inventory_id": self.item.id,
                    "qty": 5,
                    "lot": "LOT-NEW",
                    "inspector": "검사원",
                    "first_received_date": "2026-10-06",
                },
                self.db,
            )
        )
        self.assertEqual(response.status_code, 200)
        self.db.refresh(self.item)
        self.assertEqual(self.item.qty, 15)
        self.assertEqual(self.db.query(InventoryLot).filter_by(lot="LOT-NEW").one().qty, 5)

        response = asyncio.run(
            inventory_move_out(
                request_with_session(),
                {"ids": [self.item.id], "qty": 2, "lot": "LOT-NEW"},
                self.db,
            )
        )
        self.assertEqual(response.status_code, 200)
        self.db.refresh(self.item)
        self.assertEqual(self.item.qty, 13)
        self.assertEqual(self.db.query(InventoryLot).filter_by(lot="LOT-NEW").one().qty, 3)

    @patch("app.routers.inventory.save_log")
    def test_lot_excel_upload_registers_balance_without_doubling_total(self, _save_log):
        stream = BytesIO()
        pd.DataFrame(
            [{
                "품목코드": "ITEM-001",
                "Grade": "A",
                "LOT": "LOT-EXCEL",
                "수량": 4,
                "최초 입고일자": "2026-10-07",
            }]
        ).to_excel(stream, index=False)
        stream.seek(0)

        response = asyncio.run(
            upload_inventory_lot_excel(
                request_with_session(),
                UploadFile(filename="lots.xlsx", file=stream),
                self.db,
            )
        )

        self.assertEqual(response.status_code, 200)
        self.db.refresh(self.item)
        self.assertEqual(self.item.qty, 10)
        lot = self.db.query(InventoryLot).filter_by(lot="LOT-EXCEL").one()
        self.assertEqual(lot.qty, 4)
        self.assertEqual(lot.first_received_date.isoformat(), "2026-10-07")
        self.assertEqual(self.db.query(InventoryMovement).filter_by(source="LOT 엑셀 업로드 (LOT 합계 부족분 반영)").count(), 0)

    @patch("app.routers.stock.save_log")
    def test_stock_lot_excel_upload_is_idempotent(self, _save_log):
        item = Stock(
            item_code="STOCK-001",
            item_name="가계상 테스트 품목",
            category="원자재",
            grade="A",
            rev="R1",
            qty=10,
        )
        self.db.add(item)
        self.db.commit()

        def upload():
            stream = BytesIO()
            pd.DataFrame([{
                "품목코드": "STOCK-001",
                "Grade": "A",
                "LOT": "LOT-STOCK",
                "수량": 10,
            }]).to_excel(stream, index=False)
            stream.seek(0)
            return asyncio.run(
                upload_stock_lot_excel(
                    request_with_session(),
                    UploadFile(filename="stock-lots.xlsx", file=stream),
                    self.db,
                )
            )

        upload()
        upload()

        self.db.refresh(item)
        self.assertEqual(item.qty, 10)
        self.assertEqual(self.db.query(StockLot).filter_by(lot="LOT-STOCK").one().qty, 10)
        self.assertEqual(self.db.query(StockMovement).count(), 0)

    @patch("app.routers.stock.save_log")
    def test_stock_total_cannot_be_reduced_below_lot_balance(self, _save_log):
        item = Stock(
            item_code="STOCK-LOT-001",
            item_name="가계상 LOT 품목",
            category="원자재",
            grade="A",
            qty=20,
        )
        self.db.add(item)
        self.db.flush()
        self.db.add(StockLot(stock_id=item.id, item_code=item.item_code, grade="A", lot="LOT-01", qty=15))
        self.db.commit()

        response = asyncio.run(update_stock_qty(request_with_session(), {"id": item.id, "qty": 14}, self.db))

        self.assertEqual(response.status_code, 400)
        self.db.refresh(item)
        self.assertEqual(item.qty, 20)
        self.assertEqual(self.db.query(StockMovement).filter_by(item_code=item.item_code).count(), 0)

    @patch("app.routers.inventory.save_log")
    def test_lot_register_allows_empty_quantity(self, _save_log):
        response = asyncio.run(
            inventory_lot_register(
                request_with_session(),
                {"inventory_id": self.item.id, "qty": "", "lot": "LOT-EMPTY"},
                self.db,
            )
        )
        self.assertEqual(response.status_code, 200)
        self.db.refresh(self.item)
        self.assertEqual(self.item.qty, 10)
        self.assertEqual(self.db.query(InventoryLot).filter_by(lot="LOT-EMPTY").one().qty, 0)


if __name__ == "__main__":
    unittest.main()
