from fastapi.testclient import TestClient
from routes import app

def test_billing_protected():
    client = TestClient(app)
    response = client.get('/api/billing')
    assert response.status_code == 401


def test_billing_authorized():
    client = TestClient(app)
    response = client.get('/api/billing', headers={'X-API-Key': 'secret-key'})
    assert response.status_code == 200
