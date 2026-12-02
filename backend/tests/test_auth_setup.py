"""テストのログイン準備（conftest.py の client / anon_client）の確認。

Issue #5: ログインなしは 401、ログイン済みなら通ることを確かめる。
"""


def test_anon_client_without_login_returns_401(anon_client):
    res = anon_client.post("/api/v1/projects", json={"title": "ログインなし"})

    assert res.status_code == 401


def test_client_with_login_can_create_project(client):
    res = client.post("/api/v1/projects", json={"title": "ログインあり"})

    assert res.status_code == 201, res.text
