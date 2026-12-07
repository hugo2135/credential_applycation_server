"""語意模型解析（scripts/chunk_model.py）：計算表／計算欄位的 DAX，以及格式不符時的錯誤說明。"""

import uuid

import pytest

from scripts.chunk_model import ModelFormatError, parse_model


def _raw(tables, relationships=()):
    return {"updatedModel": {"clientDataModel": {"dataModel": {
        "tables": tables, "relationships": list(relationships),
    }}}}


def test_calculated_table_and_column_keep_their_dax():
    _, tables = parse_model(_raw([
        {
            "name": "Sales",
            "columns": [
                {"name": "Amount", "dataType": "Double"},
                {"name": "Tax", "dataType": "Double", "columnType": "Calculated",
                 "expression": ["Sales[Amount]", " * 0.05"]},
            ],
        },
        {
            "name": "BigSales",
            "partitions": [{"source": {"type": "Calculated", "expression": "FILTER(Sales, Sales[Amount] > 100)"}}],
            "columns": [{"name": "Amount", "dataType": "Double", "columnType": "CalculatedTableColumn"}],
        },
        {
            "name": "NoFormula",
            "columns": [{"name": "X", "dataType": "Int64", "columnType": "CalculatedTableColumn"}],
        },
    ]))
    by_name = {t["table"]: t for t in tables}

    amount, tax = by_name["Sales"]["columns"]
    assert "isCalculated" not in amount
    # TMSL 逐行陣列要接回一段 DAX
    assert tax["isCalculated"] is True and tax["expression"] == "Sales[Amount]\n * 0.05"
    assert "expression" not in by_name["Sales"]

    assert by_name["BigSales"]["expression"] == "FILTER(Sales, Sales[Amount] > 100)"
    assert "isCalculated" not in by_name["BigSales"]["columns"][0]
    # 確定是計算表但找不到公式時要標出來，不能讓人以為是一般表
    assert by_name["NoFormula"]["isCalculated"] is True and "expression" not in by_name["NoFormula"]


@pytest.mark.parametrize("data, message", [
    ([1, 2], "不是物件"),
    ({"clientDataModel": {}}, "沒有 dataModel"),
    ({"foo": 1}, "找不到 tables"),
    ({"tables": [{"name": "LocalDateTable_x", "columns": [{"name": "d"}]}, {"name": "Empty"}]}, "沒有任何含欄位或量值的表"),
])
def test_bad_structure_raises_model_format_error(data, message):
    with pytest.raises(ModelFormatError) as e:
        parse_model(data)
    assert message in str(e.value)
    assert e.value.fix


def test_upload_returns_format_error_with_fix(client, admin_token):
    headers = {"Authorization": f"Bearer {admin_token}"}
    config_id = client.post("/api/admin/pbi-configs", headers=headers,
                            json={"name": f"chunk-{uuid.uuid4().hex[:8]}"}).json()["id"]
    res = client.post("/api/admin/model/upload", headers=headers,
                      json={"pbi_config_id": config_id, "data": {"foo": 1}})
    assert res.status_code == 422
    assert "找不到 tables" in res.json()["detail"]
    assert "怎麼修" in res.json()["detail"]
