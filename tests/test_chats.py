from unittest.mock import MagicMock, patch

from tests.utils import upload_csv_helper


def _make_folder(client, headers, name):
    res = client.post("/folders/", json={"name": name}, headers=headers)
    assert res.status_code == 201
    return res.json()


def test_folder_sessions_are_folder_scoped(client, auth_headers):
    folder = _make_folder(client, auth_headers, "Finance")

    created = client.post(f"/folders/{folder['id']}/chats", json={"title": "Q3 review"}, headers=auth_headers)
    assert created.status_code == 201
    session = created.json()
    # Previously this hit the dataset handler: 404, or a session on the wrong dataset.
    assert session["folder_id"] == folder["id"]
    assert session["dataset_id"] is None

    listed = client.get(f"/folders/{folder['id']}/chats", headers=auth_headers)
    assert listed.status_code == 200
    assert [s["id"] for s in listed.json()] == [session["id"]]


def test_dataset_sessions_are_dataset_scoped(client, auth_headers):
    data = upload_csv_helper(client, auth_headers, b"a,b\n1,2", "scoped.csv")
    session = client.post(f"/datasets/{data['id']}/chats", json={"title": "t"}, headers=auth_headers).json()
    assert session["dataset_id"] == data["id"] and session["folder_id"] is None
    assert [s["id"] for s in client.get(f"/datasets/{data['id']}/chats", headers=auth_headers).json()] == [session["id"]]


def test_session_get_rename_delete(client, auth_headers):
    folder = _make_folder(client, auth_headers, "Ops")
    sid = client.post(f"/folders/{folder['id']}/chats", json={"title": "old"}, headers=auth_headers).json()["id"]

    assert client.get(f"/chats/{sid}", headers=auth_headers).json()["messages"] == []
    renamed = client.patch(f"/chats/{sid}", json={"title": "new"}, headers=auth_headers)
    assert renamed.status_code == 200 and renamed.json()["title"] == "new"
    assert client.delete(f"/chats/{sid}", headers=auth_headers).status_code == 204
    assert client.get(f"/chats/{sid}", headers=auth_headers).status_code == 404


def test_sessions_are_private(client, auth_headers, second_auth_headers):
    folder = _make_folder(client, auth_headers, "Private")
    sid = client.post(f"/folders/{folder['id']}/chats", json={"title": "mine"}, headers=auth_headers).json()["id"]
    assert client.get(f"/chats/{sid}", headers=second_auth_headers).status_code == 404
    assert client.get(f"/folders/{folder['id']}/chats", headers=second_auth_headers).status_code == 404


def test_stray_session_routes_are_gone(client, auth_headers):
    folder = _make_folder(client, auth_headers, "Routes")
    sid = client.post(f"/folders/{folder['id']}/chats", json={"title": "x"}, headers=auth_headers).json()["id"]
    # Mounting one router under three prefixes used to expose these.
    assert client.patch(f"/datasets/{sid}", json={"title": "y"}, headers=auth_headers).status_code == 405
    assert client.patch(f"/folders/{sid}", json={"title": "y"}, headers=auth_headers).status_code == 405
    assert client.get(f"/chats/{sid}/chats", headers=auth_headers).status_code == 404


def test_folder_ask_saves_to_folder_session(client, auth_headers):
    folder = _make_folder(client, auth_headers, "Sales")
    data = upload_csv_helper(client, auth_headers, b"region,amount\nEast,10", "fsales.csv")
    client.patch(f"/datasets/{data['id']}/folder", json={"folder_id": folder["id"]}, headers=auth_headers)
    sid = client.post(f"/folders/{folder['id']}/chats", json={"title": "s"}, headers=auth_headers).json()["id"]

    sql_mock = MagicMock()
    sql_mock.choices[0].message.content = f"SELECT region FROM {data['table_name']}"
    chunk = MagicMock()
    chunk.choices[0].delta.content = "East."
    with patch("app.routers.ask.client") as llm:
        llm.chat.completions.create.side_effect = [sql_mock, iter([chunk])]
        res = client.post(f"/datasets/folder/{folder['id']}/ask",
                          json={"question": "regions?", "session_id": sid}, headers=auth_headers)
    assert res.status_code == 200

    messages = client.get(f"/chats/{sid}", headers=auth_headers).json()["messages"]
    assert [m["role"] for m in messages] == ["user", "assistant"]
    assert messages[1]["content"] == "East." and messages[1]["results"] == [{"region": "East"}]
