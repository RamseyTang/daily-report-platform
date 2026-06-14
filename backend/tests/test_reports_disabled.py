"""PDF / reports 模块停用后，HTTP 入口不应再暴露。"""


def test_reports_routes_disabled(client):
    assert client.get("/api/reports").status_code == 404
    assert client.get("/api/reports/whatever.pdf").status_code == 404
