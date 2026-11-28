import io
from sqlalchemy import text
from tests.utils import upload_csv_helper

def test_upload_valid_csv(client, auth_headers):
    data = upload_csv_helper(client, auth_headers, b"name,age\nAlice,30\nBob,25", "test.csv")
    assert data["name"] == "test.csv"
    assert data["row_count"] == 2
    assert "id" in data
    assert "uploaded_at" in data
    assert "table_name" in data
    assert data["table_name"].startswith("u")  # e.g. u1_ds1_test

def test_upload_invalid_csv(client,auth_headers):
    content=b"test"
    file={"file":("test.txt",io.BytesIO(content),"text/plain")}
    response=client.post("/datasets/upload",files=file,headers=auth_headers)
    assert response.status_code==400

def test_get_dataset(client, auth_headers):
    data = upload_csv_helper(client, auth_headers, b"name,age\nAlice,30\nBob,25", "test.csv")
    dataset_id = data["id"]

    resp = client.get(f"/datasets/{dataset_id}", headers=auth_headers)
    assert resp.status_code == 200
    vals = resp.json()
    assert vals["name"] == "test.csv"
    assert vals["row_count"] == 2
    assert vals["id"] == dataset_id
    assert vals["uploaded_at"] == data["uploaded_at"]

def test_delete_dataset(client, auth_headers, db_engine):
    data = upload_csv_helper(client, auth_headers, b"name,age\nAlice,30\nBob,25", "test.csv")
    dataset_id = data["id"]
    table_name = data["table_name"]

    res = client.delete(f"/datasets/{dataset_id}", headers=auth_headers)
    assert res.status_code == 200

    del_check = client.get(f"/datasets/{dataset_id}", headers=auth_headers)
    assert del_check.status_code == 404

    # Verify the dynamic table was actually dropped from Postgres
    with db_engine.connect() as conn:
        exists = conn.execute(text(
            "SELECT EXISTS (SELECT FROM information_schema.tables WHERE table_name = :t)"
        ), {"t": table_name}).scalar()
    assert exists is False


def _column_values(db_engine, table, column):
    with db_engine.connect() as conn:
        return conn.execute(text(f'SELECT "{column}" FROM "{table}" ORDER BY _record_id')).scalars().all()


def _upload(client, headers, content: bytes, filename: str):
    return client.post("/datasets/upload", files={"file": (filename, io.BytesIO(content), "text/csv")}, headers=headers)


def test_integer_column_with_blank_after_first_1000_rows(client, auth_headers, db_engine):
    # Types used to come from the first 1000 rows; a later blank wrote "5.0" into BIGINT.
    rows = "".join(f"{i},{i}\n" for i in range(1500)) + "1500,\n"
    data = upload_csv_helper(client, auth_headers, ("id,qty\n" + rows).encode(), "late_blank.csv")
    assert data["columns"]["qty"] == "int64"
    assert data["row_count"] == 1501
    values = _column_values(db_engine, data["table_name"], "qty")
    assert values[:3] == [0, 1, 2] and values[-1] is None


def test_column_empty_in_sample_but_filled_later(client, auth_headers, db_engine):
    rows = "".join(f"{i},\n" for i in range(1200)) + "1200,late\n"
    data = upload_csv_helper(client, auth_headers, ("id,note\n" + rows).encode(), "late_fill.csv")
    assert data["columns"]["note"] == "str"
    assert _column_values(db_engine, data["table_name"], "note")[-1] == "late"


def test_mixed_column_keeps_values_as_written(client, auth_headers, db_engine):
    rows = "".join(f"{i}\n" for i in range(10_005)) + "\nabc\n"
    data = upload_csv_helper(client, auth_headers, ("code\n" + rows).encode(), "mixed.csv")
    assert data["columns"]["code"] == "str"
    values = _column_values(db_engine, data["table_name"], "code")
    assert values[0] == "0" and values[10_004] == "10004" and values[-1] == "abc"  # not "0.0"


def test_boolean_column_with_blanks(client, auth_headers, db_engine):
    data = upload_csv_helper(client, auth_headers, b"id,flag\n1,True\n2,\n3,False\n", "flags.csv")
    assert data["columns"]["flag"] == "bool"
    assert _column_values(db_engine, data["table_name"], "flag") == [True, None, False]


def test_uppercase_extension_is_accepted(client, auth_headers):
    assert _upload(client, auth_headers, b"a,b\n1,2\n", "REPORT.CSV").status_code == 201


def test_reserved_column_name_is_rejected(client, auth_headers):
    res = _upload(client, auth_headers, b"_record_id,x\n1,2\n", "reserved.csv")
    assert res.status_code == 400 and "reserved" in res.json()["detail"]


def test_row_count_counts_rows_not_lines(client, auth_headers):
    data = upload_csv_helper(client, auth_headers, b'a,b\n"line1\nline2",2\n', "multiline.csv")
    assert data["row_count"] == 1


def test_entirely_empty_column_still_rejected(client, auth_headers):
    res = _upload(client, auth_headers, b"a,b\n1,\n2,\n", "empty_col.csv")
    assert res.status_code == 400 and "entirely empty" in res.json()["detail"]


def test_malformed_row_later_in_file_is_a_client_error(client, auth_headers):
    rows = "".join(f"{i},{i}\n" for i in range(2000)) + "1,2,3,4\n"
    res = _upload(client, auth_headers, ("a,b\n" + rows).encode(), "malformed.csv")
    assert res.status_code == 400 and "Could not parse CSV" in res.json()["detail"]
