import pytest
from httpx import AsyncClient

from app.core.config import settings


@pytest.mark.parametrize(
    ("path", "heading"),
    [
        ("/privacy?lang=en", "Privacy Policy"),
        ("/privacy-policy?lang=it", "Informativa privacy"),
        ("/terms?lang=en", "Terms &amp; Conditions"),
        ("/terms-and-conditions?lang=it", "Termini e condizioni"),
        ("/sources?lang=en", "Scientific Sources &amp; Citations"),
        ("/scientific-sources?lang=it", "Fonti scientifiche e citazioni"),
    ],
)
async def test_public_legal_pages_are_available(client: AsyncClient, path: str, heading: str):
    response = await client.get(path)

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert heading in response.text
    assert response.headers["content-language"] in {"en", "it"}
    assert "Authorization" not in response.request.headers


async def test_legal_page_uses_accept_language(client: AsyncClient):
    response = await client.get("/privacy", headers={"Accept-Language": "it-IT,it;q=0.9,en;q=0.8"})

    assert response.status_code == 200
    assert response.headers["content-language"] == "it"
    assert "Informativa privacy" in response.text


async def test_unknown_language_falls_back_to_english(client: AsyncClient):
    response = await client.get("/terms?lang=fr", headers={"Accept-Language": "fr-FR"})

    assert response.status_code == 200
    assert response.headers["content-language"] == "en"
    assert "Terms &amp; Conditions" in response.text


async def test_legal_stylesheet_is_served(client: AsyncClient):
    response = await client.get("/static/legal/legal.css")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/css")


async def test_legal_pages_identify_the_operator(client: AsyncClient, monkeypatch):
    monkeypatch.setattr(settings, "LEGAL_OPERATOR_NAME", "Ada Rossi")
    monkeypatch.setattr(settings, "LEGAL_OPERATOR_ADDRESS", "Via Test 1, Milano")
    monkeypatch.setattr(settings, "LEGAL_VAT_NUMBER", "IT000")
    monkeypatch.setattr(settings, "LEGAL_CONTACT_EMAIL", "privacy@example.test")
    for path in ("/privacy", "/terms"):
        for lang in ("it", "en"):
            text = (await client.get(f"{path}?lang={lang}")).text
            assert "Ada Rossi" in text and "Via Test 1, Milano" in text and "IT000" in text
            assert "mailto:privacy@example.test" in text
            assert "{{" not in text
