from __future__ import annotations

from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import urllib.error

ROOT = Path(__file__).resolve().parents[1]
FACTORY_CFG = ROOT / "factory/.config/factory"
if str(FACTORY_CFG) not in sys.path:
    sys.path.insert(0, str(FACTORY_CFG))

from lib.ledger import FactoryLedger  # noqa: E402
from lib.llm_router import request_bytes_with_socks_fallback  # noqa: E402
from lib.niche_researcher import (  # noqa: E402
    MAX_CRAWL_BYTES,
    USER_AGENT,
    CrawlBundle,
    NicheResearcher,
    NicheResearcherConfig,
    SuperCrawler,
    _build_neon_synthesis_prompt,
    _build_triage_prompt,
    _default_http_get,
    _ground_and_validate_opportunities,
    _resolve_region_language,
    consume_research_wake_marker,
    has_research_wake_marker,
    load_niche_researcher_config,
    save_niche_researcher_config,
    summarize_niche_researcher_state,
    write_research_wake_marker,
)


def _make_stream_json(*, model: str, conv_id: str, payload: dict, input_tokens: int, output_tokens: int, reasoning_tokens: int = 0) -> str:
    lines = [
        json.dumps({"event": "init", "conversation_id": conv_id, "init": {"model": model}}),
        json.dumps(
            {
                "event": "step_update",
                "step_update": {
                    "step_type": "agent_response",
                    "state": "DONE",
                    "duration_seconds": 1.25,
                    "usage": {
                        "input_tokens": input_tokens,
                        "output_tokens": output_tokens,
                        "reasoning_tokens": reasoning_tokens,
                    },
                },
            }
        ),
        json.dumps({"event": "result", "result": {"response": json.dumps(payload, ensure_ascii=False)}}),
    ]
    return "\n".join(lines)


def _make_signals(count: int = 18, *, source_id: str = "habr_api_ru") -> list[dict]:
    return [
        {
            "source_id": source_id,
            "signal_kind": "pain_thread",
            "title": f"Signal {idx}: manual B2B compliance workflow pain",
            "url": f"https://example.com/signals/{idx}",
            "summary": f"Teams spend hours manually reconciling workflow step {idx}.",
            "upvotes": 40 - idx,
            "comments": 15,
            "engagement_score": float(100 - idx),
        }
        for idx in range(count)
    ]


class _FakeApiClient:
    def __init__(self, claim_handler) -> None:
        self._claim_handler = claim_handler
        self.claim_calls: list[dict] = []
        self.progress_calls: list[dict] = []
        self.complete_calls: list[dict] = []
        self.fail_calls: list[dict] = []

    def claim_job(self, **kwargs) -> dict:
        self.claim_calls.append(dict(kwargs))
        return self._claim_handler(kwargs)

    def report_progress(self, job_id: str, **kwargs) -> dict:
        self.progress_calls.append({"job_id": job_id, **kwargs})
        return {"ok": True}

    def complete_job(self, job_id: str, **kwargs) -> dict:
        self.complete_calls.append({"job_id": job_id, **kwargs})
        return {"ok": True, "ingested": len(kwargs.get("opportunities") or [])}

    def fail_job(self, job_id: str, **kwargs) -> dict:
        self.fail_calls.append({"job_id": job_id, **kwargs})
        return {"ok": True}


class _FakeCrawler:
    def __init__(self, bundle: CrawlBundle) -> None:
        self._bundle = bundle
        self.calls: list[dict] = []

    def crawl(self, **kwargs) -> CrawlBundle:
        self.calls.append(dict(kwargs))
        return self._bundle


class FactoryNicheResearcherTests(unittest.TestCase):
    def test_config_roundtrip_and_paused_env_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "niche-researcher.json"
            original = NicheResearcherConfig(
                enabled=True,
                paused=False,
                base_url="https://niches.butakov.su",
                worker_id="worker-test",
                schedule_cron="0 6 * * *",
                schedule_tz="Europe/Moscow",
                crawler_triage_model="gemini-helium-medium",
                synthesis_model="gemini-4-neon-xhigh",
                max_opportunities=5,
            )
            save_niche_researcher_config(original, config_path=cfg_path)
            self.assertTrue(cfg_path.is_file())

            loaded = load_niche_researcher_config(cfg_path, env={})
            self.assertTrue(loaded.enabled)
            self.assertFalse(loaded.paused)
            self.assertEqual(loaded.schedule_cron, "0 6 * * *")
            self.assertEqual(loaded.schedule_tz, "Europe/Moscow")
            self.assertEqual(loaded.synthesis_model, "gemini-4-neon-xhigh")
            self.assertEqual(loaded.crawler_triage_model, "gemini-helium-medium")
            self.assertEqual(loaded.worker_id, "worker-test")
            self.assertEqual(loaded.max_opportunities, 5)

            overridden = load_niche_researcher_config(
                cfg_path,
                env={"FACTORY_NICHE_RESEARCHER_PAUSED": "true"},
            )
            self.assertTrue(overridden.paused)

            unpaused = load_niche_researcher_config(
                cfg_path,
                env={"FACTORY_NICHE_RESEARCHER_PAUSED": "0"},
            )
            self.assertFalse(unpaused.paused)

    def test_wake_marker_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wake_path = Path(tmp) / "niche-research-wake.json"
            self.assertFalse(has_research_wake_marker(wake_path=wake_path))
            self.assertIsNone(consume_research_wake_marker(wake_path=wake_path))

            written = write_research_wake_marker(
                {
                    "job_id": "job-42",
                    "region_code": "es",
                    "focus_topic": "verifactu",
                    "requested_by": "linroot",
                },
                wake_path=wake_path,
            )
            self.assertEqual(written, wake_path)
            self.assertTrue(has_research_wake_marker(wake_path=wake_path))

            consumed = consume_research_wake_marker(wake_path=wake_path)
            self.assertIsNotNone(consumed)
            assert consumed is not None
            self.assertEqual(consumed["job_id"], "job-42")
            self.assertEqual(consumed["region_code"], "ES")
            self.assertEqual(consumed["focus_topic"], "verifactu")
            self.assertEqual(consumed["requested_by"], "linroot")
            self.assertIn("requested_at", consumed)

            self.assertFalse(has_research_wake_marker(wake_path=wake_path))
            self.assertIsNone(consume_research_wake_marker(wake_path=wake_path))

    def test_super_crawler_ru_and_es_offline_with_partial_error_tolerance(self) -> None:
        def fake_fetch(url: str, _timeout: float) -> bytes:
            if "habr.com/kek/v2/articles/" in url:
                return json.dumps(
                    {
                        "articleRefs": {
                            "101": {
                                "titleHtml": "<b>B2B</b> automation pain in RU",
                                "statistics": {"score": 45, "commentsCount": 18, "readingCount": 6000},
                                "leadData": {"textHtml": "<p>Manual reporting eats 10h/week</p>"},
                                "timePublished": "2026-12-29T00:00:00+03:00",
                            }
                        }
                    }
                ).encode("utf-8")
            if "api.vc.ru/v2.8/timeline" in url:
                return json.dumps(
                    {
                        "result": {
                            "items": [
                                {
                                    "data": {
                                        "title": "Marketplace sellers complain about returns",
                                        "url": "https://vc.ru/services/999-returns",
                                        "intro": "Sellers need automated reconciliation.",
                                        "likes": {"summ": 32},
                                        "counters": {"comments": 14, "hits": 4500},
                                    }
                                }
                            ]
                        }
                    }
                ).encode("utf-8")
            if "api.hh.ru/vacancies" in url:
                return json.dumps(
                    {
                        "found": 150,
                        "items": [
                            {
                                "name": "Automation Engineer",
                                "alternate_url": "https://hh.ru/vacancy/12345",
                                "employer": {"name": "Acme LLC"},
                                "snippet": {"requirement": "1C API", "responsibility": "Automate ops"},
                            }
                        ],
                    }
                ).encode("utf-8")
            if "t.me/s/" in url:
                return (
                    '<div class="tgme_widget_message_bubble">'
                    '<div class="tgme_widget_message_text">'
                    "Founders report sharp rise in 152-FZ compliance audits across SMBs"
                    "</div>"
                    '<span class="tgme_widget_message_views">2.4K</span>'
                    '<a class="tgme_widget_message_date" href="https://t.me/vcnews/777"></a>'
                    "</div>"
                ).encode("utf-8")
            if "suggestqueries.google.com/complete/search" in url:
                return json.dumps(["seed", ["crm for clinics", "crm for dental"]]).encode("utf-8")
            if "hn.algolia.com/api/v1/search_by_date" in url:
                return json.dumps(
                    {
                        "hits": [
                            {
                                "objectID": "444",
                                "title": "Ask HN: Best microsaas for compliance?",
                                "url": "",
                                "story_text": "Looking for alternatives to spreadsheets.",
                                "points": 28,
                                "num_comments": 16,
                                "created_at": "2026-12-29T01:00:00Z",
                            }
                        ]
                    }
                ).encode("utf-8")
            if "api.github.com/search/repositories" in url:
                return json.dumps(
                    {
                        "items": [
                            {
                                "full_name": "acme/verifactu-cli",
                                "html_url": "https://github.com/acme/verifactu-cli",
                                "stargazers_count": 120,
                                "open_issues_count": 14,
                                "description": "CLI tool for Spanish invoice compliance",
                            }
                        ]
                    }
                ).encode("utf-8")
            if "reddit.com/r/" in url:
                return json.dumps(
                    {
                        "data": {
                            "children": [
                                {
                                    "data": {
                                        "title": "Duda sobre VeriFactu para autonomos",
                                        "permalink": "/r/emprendedores/comments/abc/verifactu/",
                                        "selftext": "No encuentro software sencillo para facturar.",
                                        "ups": 42,
                                        "num_comments": 19,
                                    }
                                }
                            ]
                        }
                    }
                ).encode("utf-8")
            if "meneame.net/rss" in url:
                return (
                    '<?xml version="1.0" encoding="UTF-8"?>'
                    '<rss version="2.0" xmlns:meneame="http://meneame.net/faq-es.php">'
                    "<channel><item>"
                    "<title>Cambios en facturacion electronica pymes</title>"
                    "<link>https://www.meneame.net/story/cambios-facturacion</link>"
                    "<description>Impacto para autonomos en Espana</description>"
                    "<meneame:votes>185</meneame:votes>"
                    "<meneame:comments>42</meneame:comments>"
                    "</item></channel></rss>"
                ).encode("utf-8")
            raise AssertionError(f"Unexpected URL: {url}")

        crawler = SuperCrawler(timeout_s=5.0, fetch_fn=fake_fetch)
        ru_bundle = crawler.crawl(region_code="RU")
        self.assertEqual(ru_bundle.errors, [])
        for src in (
            "habr_api_ru",
            "vc_api_ru",
            "hh_ru_jobs",
            "telegram_ru",
            "autocomplete_ru",
            "hn_benchmark",
            "github_competitors",
        ):
            self.assertIn(src, ru_bundle.sources_ok)
        ru_urls = {s["url"] for s in ru_bundle.signals}
        self.assertIn("https://habr.com/ru/articles/101/", ru_urls)
        self.assertIn("https://vc.ru/services/999-returns", ru_urls)
        self.assertIn("https://hh.ru/vacancy/12345", ru_urls)
        self.assertIn("https://t.me/vcnews/777", ru_urls)
        self.assertIn("https://news.ycombinator.com/item?id=444", ru_urls)
        self.assertIn("https://github.com/acme/verifactu-cli", ru_urls)
        self.assertTrue(any(k["source"] == "hh_ru" and k["job_postings_count"] == 150 for k in ru_bundle.keywords))
        self.assertTrue(any(c["name"] == "acme/verifactu-cli" for c in ru_bundle.competitors))

        es_bundle = crawler.crawl(region_code="ES")
        self.assertEqual(es_bundle.errors, [])
        for src in ("reddit_es", "meneame_es", "autocomplete_es", "hn_benchmark", "github_competitors"):
            self.assertIn(src, es_bundle.sources_ok)
        meneame = [s for s in es_bundle.signals if s["source_id"] == "meneame_es"]
        self.assertEqual(len(meneame), 1)
        self.assertEqual(meneame[0]["upvotes"], 185)
        self.assertEqual(meneame[0]["comments"], 42)
        self.assertTrue(any(s["source_id"] == "reddit_es" for s in es_bundle.signals))
        self.assertTrue(any(k["source"] == "google_autocomplete" for k in es_bundle.keywords))

        # Partial failure: one broken source must not break other sources
        def partial_fail_fetch(url: str, timeout: float) -> bytes:
            if "api.vc.ru" in url:
                raise RuntimeError("boom_vc_down")
            return fake_fetch(url, timeout)

        resilient = SuperCrawler(timeout_s=5.0, fetch_fn=partial_fail_fetch).crawl(region_code="RU")
        self.assertTrue(any(err.startswith("vc_api_ru:RuntimeError:") for err in resilient.errors))
        self.assertNotIn("vc_api_ru", resilient.sources_ok)
        self.assertIn("habr_api_ru", resilient.sources_ok)
        self.assertIn("hh_ru_jobs", resilient.sources_ok)

    def test_ground_and_validate_opportunities_strips_hallucinations_and_falls_back(self) -> None:
        crawled = _make_signals(3)
        raw_opps = [
            {
                "title": "Grounded Opportunity",
                "slug": "grounded-opp",
                "dossier": {
                    "evidence_citations": [
                        {"title": "Real signal", "url": crawled[0]["url"], "snippet": "Valid"},
                        {"title": "Fake signal", "url": "https://hallucinated.example/nope", "snippet": "Bad"},
                    ]
                },
            },
            {
                "title": "Fallback Opportunity",
                "slug": "fallback-opp",
                "dossier": {
                    "evidence_citations": [
                        {"title": "Only fake", "url": "https://invented.example/404", "snippet": "Bad"},
                    ]
                },
            },
        ]

        verified = _ground_and_validate_opportunities(raw_opps, crawled_signals=crawled, max_opportunities=5)
        self.assertEqual(len(verified), 2)

        first_urls = [c["url"] for c in verified[0]["dossier"]["evidence_citations"]]
        self.assertEqual(first_urls, [crawled[0]["url"]])

        second_urls = [c["url"] for c in verified[1]["dossier"]["evidence_citations"]]
        self.assertEqual(second_urls, [crawled[0]["url"], crawled[1]["url"]])

    def test_tick_end_to_end_progress_tokens_schedule_dedupe_and_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ledger = FactoryLedger(db_path=root / "state.db")
            cfg_path = root / "niche-researcher.json"
            wake_path = root / "wake.json"
            state_path = root / "state.json"
            save_niche_researcher_config(
                NicheResearcherConfig(
                    enabled=True,
                    paused=False,
                    worker_id="worker-e2e",
                    schedule_cron="0 6 * * *",
                    schedule_tz="Europe/Moscow",
                    allow_scheduled_run=True,
                    use_helium_triage=True,
                    crawler_triage_model="gemini-helium-medium",
                    synthesis_model="gemini-4-neon-xhigh",
                    wake_file=str(wake_path),
                    state_file=str(state_path),
                ),
                config_path=cfg_path,
            )

            crawled_signals = _make_signals(18)
            bundle = CrawlBundle(
                region_code="RU",
                focus_topic="",
                signals=crawled_signals,
                keywords=[{"keyword": "crm", "language": "ru", "source": "hh_ru"}],
                competitors=[{"name": "Acme", "domain": "acme.ru"}],
                sources_ok=["habr_api_ru", "hh_ru_jobs"],
                errors=[],
            )
            crawler = _FakeCrawler(bundle)

            def claim_handler(kwargs: dict) -> dict:
                if kwargs.get("create_scheduled_if_idle"):
                    return {
                        "job": {
                            "id": "job-sched-1",
                            "region_code": "RU",
                            "trigger": "scheduled_0600",
                            "max_opportunities": 3,
                        },
                        "region_context": {"profile": {"code": "RU", "language": "ru", "currency": "RUB"}},
                    }
                return {"job": None}

            api = _FakeApiClient(claim_handler)
            agy_calls: list[dict] = []

            def fake_agy_runner(prompt: str, *, model: str, timeout_s: float, env_path=None) -> tuple[int, str, str]:
                agy_calls.append({"model": model, "prompt_len": len(prompt), "timeout_s": timeout_s})
                if model == "gemini-helium-medium":
                    out = _make_stream_json(
                        model="gemini-helium-medium",
                        conv_id="conv-triage-1",
                        payload={
                            "selected_indices": [0, 1, 2],
                            "emerging_themes": [{"theme": "compliance", "why_interesting": "hiring spike", "indices": [0, 1]}],
                        },
                        input_tokens=400,
                        output_tokens=90,
                        reasoning_tokens=20,
                    )
                    return 0, out, ""
                out = _make_stream_json(
                    model="gemini-4-neon-xhigh",
                    conv_id="conv-synth-1",
                    payload={
                        "result_summary": "Synthesized 1 high-conviction RU dossier.",
                        "opportunities": [
                            {
                                "title": "Automated 152-FZ Audit Copilot",
                                "slug": "152fz-audit-copilot",
                                "category": "micro_saas",
                                "dossier": {
                                    "executive_summary": "Automates compliance evidence collection.",
                                    "evidence_citations": [
                                        {"title": crawled_signals[0]["title"], "url": crawled_signals[0]["url"]},
                                        {"title": "Hallucinated", "url": "https://fake.invalid/nope"},
                                    ],
                                },
                            }
                        ],
                    },
                    input_tokens=1500,
                    output_tokens=600,
                    reasoning_tokens=300,
                )
                return 0, out, ""

            # 2026-12-29 06:05 MSK == 2026-12-29 03:05 UTC
            ts_0605_msk = datetime(2026, 12, 29, 3, 5, tzinfo=timezone.utc).timestamp()
            ts_0610_msk = datetime(2026, 12, 29, 3, 10, tzinfo=timezone.utc).timestamp()
            clock = {"now": ts_0605_msk}

            researcher = NicheResearcher(
                ledger,
                config_path=cfg_path,
                api_client=api,
                crawler=crawler,
                agy_runner=fake_agy_runner,
                env={"NICHE_FINDER_API_TOKEN": "tok-test"},
                now_fn=lambda: clock["now"],
            )

            res1 = researcher.tick()
            self.assertTrue(res1["ok"])
            self.assertEqual(res1["job_id"], "job-sched-1")
            self.assertEqual(res1["opportunities_created"], 1)

            self.assertEqual(len(api.claim_calls), 1)
            self.assertTrue(api.claim_calls[0]["create_scheduled_if_idle"])

            statuses = [c["status"] for c in api.progress_calls]
            self.assertEqual(statuses, ["crawling", "triaging", "synthesizing", "verifying"])
            self.assertEqual([c["model"] for c in agy_calls], ["gemini-helium-medium", "gemini-4-neon-xhigh"])

            self.assertEqual(len(api.complete_calls), 1)
            completed_opps = api.complete_calls[0]["opportunities"]
            self.assertEqual(len(completed_opps), 1)
            cit_urls = [c["url"] for c in completed_opps[0]["dossier"]["evidence_citations"]]
            self.assertEqual(cit_urls, [crawled_signals[0]["url"]])

            token_rows = ledger.list_token_usage(scope="niche_researcher")
            self.assertEqual(len(token_rows), 2)
            by_role = {r.role: r for r in token_rows}
            self.assertEqual(by_role["crawler_triage"].input_tokens, 400)
            self.assertEqual(by_role["crawler_triage"].output_tokens, 90)
            self.assertEqual(by_role["neon_researcher"].input_tokens, 1500)
            self.assertEqual(by_role["neon_researcher"].output_tokens, 600)
            self.assertEqual(by_role["neon_researcher"].reasoning_tokens, 300)

            saved_state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(saved_state["last_scheduled_slot_key"], "2026-12-29T03:00Z")

            # Second tick at 06:10 MSK must NOT fire a duplicate scheduled run
            clock["now"] = ts_0610_msk
            res2 = researcher.tick()
            self.assertTrue(res2["ok"])
            self.assertTrue(res2.get("skipped"))
            self.assertEqual(res2.get("reason"), "no_queued_jobs")
            self.assertEqual(len(api.claim_calls), 2)
            self.assertFalse(api.claim_calls[1]["create_scheduled_if_idle"])

            st = researcher.status()
            self.assertEqual(st["next_scheduled_run_utc"], "2026-12-30T03:00:00Z")
            self.assertIsNotNone(st["next_scheduled_run_local"])
            self.assertEqual(st["last_scheduled_slot_key"], "2026-12-29T03:00Z")

    def test_tick_agy_nonzero_calls_fail_job_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ledger = FactoryLedger(db_path=root / "state.db")
            cfg_path = root / "niche-researcher.json"
            save_niche_researcher_config(
                NicheResearcherConfig(
                    enabled=True,
                    paused=False,
                    allow_scheduled_run=False,
                    use_helium_triage=False,
                    wake_file=str(root / "wake.json"),
                    state_file=str(root / "state.json"),
                ),
                config_path=cfg_path,
            )
            crawler = _FakeCrawler(
                CrawlBundle(
                    region_code="RU",
                    focus_topic="ops",
                    signals=_make_signals(3),
                    keywords=[],
                    competitors=[],
                    sources_ok=["habr_api_ru"],
                    errors=[],
                )
            )
            api = _FakeApiClient(
                lambda _kw: {
                    "job": {"id": "job-fail-1", "region_code": "RU", "trigger": "manual"},
                    "region_context": {},
                }
            )

            researcher = NicheResearcher(
                ledger,
                config_path=cfg_path,
                api_client=api,
                crawler=crawler,
                agy_runner=lambda *_a, **_kw: (1, "", "model overloaded"),
                env={"NICHE_FINDER_API_TOKEN": "tok-test"},
            )
            res = researcher.tick()
            self.assertFalse(res["ok"])
            self.assertEqual(res["job_id"], "job-fail-1")
            self.assertEqual(len(api.complete_calls), 0)
            self.assertEqual(len(api.fail_calls), 1)
            self.assertEqual(api.fail_calls[0]["job_id"], "job-fail-1")
            self.assertIn("rc=1", api.fail_calls[0]["error_message"])

    def test_request_bytes_with_socks_fallback_and_default_http_get(self) -> None:
        with self.assertRaises(ValueError):
            request_bytes_with_socks_fallback("GET", "file:///etc/passwd", {}, 5.0)
        with self.assertRaises(ValueError):
            request_bytes_with_socks_fallback("GET", "ftp://example.com/a", {}, 5.0)

        captured: list[dict] = []

        def fake_run(cmd, input=None, capture_output=False, text=False, timeout=None, check=False):
            captured.append(
                {
                    "cmd": list(cmd),
                    "input": input,
                    "text": text,
                    "timeout": timeout,
                }
            )
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=b"0123456789abcdef\n200",
                stderr=b"",
            )

        with (
            mock.patch.dict(os.environ, {"ALL_PROXY": "socks5h://127.0.0.1:1080"}, clear=False),
            mock.patch("lib.llm_router.shutil.which", return_value="/usr/bin/curl"),
            mock.patch("lib.llm_router.subprocess.run", side_effect=fake_run),
        ):
            data = request_bytes_with_socks_fallback(
                "GET",
                "https://example.com/feed?q=1",
                {"User-Agent": "ua-test", "X-Custom": 'val"quote'},
                9.0,
                max_bytes=10,
                max_redirs=3,
            )
            self.assertEqual(data, b"0123456789")
            self.assertEqual(len(captured), 1)
            call = captured[0]
            self.assertFalse(call["text"])
            cmd = call["cmd"]
            self.assertIn("-K", cmd)
            self.assertIn("--location", cmd)
            self.assertIn("3", cmd)
            self.assertIn("--proto", cmd)
            self.assertIn("=http,https", cmd)
            self.assertIn("--proto-redir", cmd)
            self.assertNotIn("https://example.com/feed?q=1", cmd)
            stdin_cfg = call["input"].decode("utf-8")
            self.assertIn('url = "https://example.com/feed?q=1"', stdin_cfg)
            self.assertIn('request = "GET"', stdin_cfg)
            self.assertIn('header = "User-Agent: ua-test"', stdin_cfg)
            self.assertIn('header = "X-Custom: val\\"quote"', stdin_cfg)

            body = _default_http_get("https://habr.com/kek/v2/articles/", timeout_s=7.0)
            self.assertEqual(body, b"0123456789abcdef")
            default_cfg = captured[1]["input"].decode("utf-8")
            self.assertIn(f'header = "User-Agent: {USER_AGENT}"', default_cfg)
            self.assertIn('header = "Accept: application/json, application/xml, text/html;q=0.8, */*;q=0.5"', default_cfg)

        def fake_http_err(cmd, **_kw):
            return subprocess.CompletedProcess(cmd, 0, stdout=b"ERRBODY-TOO-LONG\n503", stderr=b"")

        with (
            mock.patch.dict(os.environ, {"HTTPS_PROXY": "socks5://127.0.0.1:1080"}, clear=False),
            mock.patch("lib.llm_router.shutil.which", return_value="/usr/bin/curl"),
            mock.patch("lib.llm_router.subprocess.run", side_effect=fake_http_err),
        ):
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                request_bytes_with_socks_fallback("GET", "https://example.com/err", {}, 5.0, max_bytes=7)
            self.assertEqual(ctx.exception.code, 503)
            self.assertEqual(ctx.exception.read(), b"ERRBODY")

        with (
            mock.patch.dict(os.environ, {"HTTPS_PROXY": "socks5://127.0.0.1:1080"}, clear=False),
            mock.patch("lib.llm_router.shutil.which", return_value="/usr/bin/curl"),
            mock.patch(
                "lib.llm_router.subprocess.run",
                side_effect=subprocess.TimeoutExpired(cmd="curl", timeout=5.0),
            ),
        ):
            with self.assertRaises(TimeoutError):
                request_bytes_with_socks_fallback("GET", "https://example.com/slow", {}, 5.0)

        with (
            mock.patch.dict(os.environ, {"HTTPS_PROXY": "socks5://127.0.0.1:1080"}, clear=False),
            mock.patch("lib.llm_router.shutil.which", return_value="/usr/bin/curl"),
            mock.patch(
                "lib.llm_router.subprocess.run",
                return_value=subprocess.CompletedProcess(["curl"], 7, stdout=b"", stderr=b"connect failed"),
            ),
        ):
            with self.assertRaises(urllib.error.URLError) as ctx_url:
                request_bytes_with_socks_fallback("GET", "https://example.com/down", {}, 5.0)
            self.assertIn("connect failed", str(ctx_url.exception))

        seen_req: list[urllib.request.Request] = []

        class _FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

            def read(self, n=-1):
                self.n = n
                return b"x" * (MAX_CRAWL_BYTES + 100)

        def fake_urlopen(req, timeout=None):
            seen_req.append(req)
            return _FakeResp()

        clean_env = {
            k: v
            for k, v in os.environ.items()
            if k.lower() not in ("http_proxy", "https_proxy", "all_proxy")
        }
        with (
            mock.patch.dict(os.environ, clean_env, clear=True),
            mock.patch("lib.llm_router.urllib.request.urlopen", side_effect=fake_urlopen),
        ):
            out_bytes = _default_http_get("https://example.com/direct", timeout_s=6.0)
            self.assertEqual(len(out_bytes), MAX_CRAWL_BYTES)
            self.assertEqual(seen_req[0].get_header("User-agent"), USER_AGENT)
            self.assertIn("application/json", seen_req[0].get_header("Accept"))

    def test_crawl_telemetry_persisted_in_complete_job_state_ledger_and_summary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ledger = FactoryLedger(db_path=root / "state.db")
            cfg_path = root / "niche-researcher.json"
            state_path = root / "state.json"
            wake_path = root / "wake.json"
            save_niche_researcher_config(
                NicheResearcherConfig(
                    enabled=True,
                    paused=False,
                    worker_id="worker-tel",
                    allow_scheduled_run=False,
                    use_helium_triage=False,
                    wake_file=str(wake_path),
                    state_file=str(state_path),
                ),
                config_path=cfg_path,
            )
            ledger.record_niche_promotion(
                idempotency_key="promo-1",
                cluster_id=7,
                repo="niche-finder",
                repo_path="/home/linroot/code/niche-finder",
                issue_id="nf-101",
                title="Promote compliance SaaS",
                requested_by="linroot",
                note="high conviction",
                payload={"score": 0.9},
                now=1700000000.0,
            )

            many_errors = [f"vc_api_ru:TimeoutError:{'x' * 400}" if i == 0 else f"src_{i}:Err:msg_{i}" for i in range(25)]
            bundle = CrawlBundle(
                region_code="RU",
                focus_topic="compliance",
                signals=_make_signals(4),
                keywords=[{"keyword": "152fz", "language": "ru", "source": "hh_ru"}],
                competitors=[{"name": "Acme"}],
                sources_ok=["habr_api_ru", "hh_ru_jobs"],
                errors=many_errors,
            )
            api = _FakeApiClient(
                lambda _kw: {
                    "job": {"id": "job-tel-1", "region_code": "RU", "trigger": "manual"},
                    "region_context": {},
                }
            )
            clock = {"t": 1700000100.0}

            def tick_clock() -> float:
                clock["t"] += 0.25
                return clock["t"]

            def synth_ok(_prompt, *, model, timeout_s, env_path=None):
                out = _make_stream_json(
                    model=model,
                    conv_id="conv-tel",
                    payload={
                        "result_summary": "ok",
                        "opportunities": [
                            {
                                "title": "Opp 1",
                                "slug": "opp-1",
                                "dossier": {"evidence_citations": [{"title": "s0", "url": "https://example.com/signals/0"}]},
                            }
                        ],
                    },
                    input_tokens=100,
                    output_tokens=50,
                )
                return 0, out, ""

            researcher = NicheResearcher(
                ledger,
                config_path=cfg_path,
                api_client=api,
                crawler=_FakeCrawler(bundle),
                agy_runner=synth_ok,
                env={"NICHE_FINDER_API_TOKEN": "super-secret-tok"},
                now_fn=tick_clock,
            )
            res = researcher.tick()
            self.assertTrue(res["ok"])
            self.assertEqual(len(api.complete_calls), 1)
            crawl_tel = api.complete_calls[0]["telemetry"]["crawl"]
            self.assertEqual(crawl_tel["region_code"], "RU")
            self.assertEqual(crawl_tel["signals_crawled"], 4)
            self.assertEqual(crawl_tel["keywords_added"], 1)
            self.assertEqual(crawl_tel["competitors_added"], 1)
            self.assertEqual(crawl_tel["sources_ok"], ["habr_api_ru", "hh_ru_jobs"])
            self.assertEqual(crawl_tel["sources_ok_count"], 2)
            self.assertEqual(crawl_tel["crawl_errors_count"], 25)
            self.assertEqual(len(crawl_tel["crawl_errors"]), 20)
            self.assertEqual(len(crawl_tel["crawl_errors"][0]), 300)
            self.assertEqual(crawl_tel["source_health"], "degraded")
            self.assertGreaterEqual(crawl_tel["duration_ms"], 200)

            saved_state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertNotIn("super-secret-tok", json.dumps(saved_state))
            self.assertEqual(saved_state["last_crawl"]["job_id"], "job-tel-1")
            self.assertEqual(saved_state["last_crawl"]["source_health"], "degraded")
            self.assertEqual(saved_state["source_health"]["habr_api_ru"]["status"], "ok")
            self.assertEqual(saved_state["source_health"]["habr_api_ru"]["ok_count"], 1)
            self.assertEqual(saved_state["source_health"]["vc_api_ru"]["status"], "error")
            self.assertEqual(saved_state["source_health"]["vc_api_ru"]["error_count"], 1)
            recent0 = saved_state["recent_jobs"][0]
            self.assertEqual(recent0["sources_ok_count"], 2)
            self.assertEqual(recent0["crawl_errors_count"], 25)
            self.assertEqual(recent0["source_health"], "degraded")
            self.assertEqual(recent0["signals_crawled"], 4)

            crawl_evs = ledger.list_events(kind="niche_researcher_crawl")
            self.assertEqual(len(crawl_evs), 1)
            self.assertEqual(crawl_evs[0].payload["job_id"], "job-tel-1")
            self.assertEqual(crawl_evs[0].payload["source_health"], "degraded")

            # Remove last_crawl from state JSON to verify ledger fallback
            saved_state.pop("last_crawl", None)
            state_path.write_text(json.dumps(saved_state), encoding="utf-8")
            ro_ledger = FactoryLedger(db_path=root / "state.db", read_only=True)
            summary = summarize_niche_researcher_state(
                ro_ledger,
                config_path=cfg_path,
                env={"NICHE_FINDER_API_TOKEN": "super-secret-tok"},
                now=clock["t"],
            )
            self.assertNotIn("super-secret-tok", json.dumps(summary))
            self.assertTrue(summary["token_configured"])
            self.assertEqual(summary["last_crawl"]["job_id"], "job-tel-1")
            self.assertEqual(summary["promotions"]["total"], 1)
            self.assertEqual(summary["promotions"]["recent"][0]["issue_id"], "nf-101")
            self.assertTrue(summary["last_ok"])
            self.assertEqual(summary["last_job_id"], "job-tel-1")

            st = researcher.status()
            self.assertEqual(st["last_crawl"]["job_id"], "job-tel-1")
            self.assertEqual(st["promotions"]["total"], 1)

            # Downstream failure after Stage A crawl preserves crawl telemetry
            api_fail = _FakeApiClient(
                lambda _kw: {
                    "job": {"id": "job-tel-fail", "region_code": "RU", "trigger": "manual"},
                    "region_context": {},
                }
            )
            fail_bundle = CrawlBundle(
                region_code="RU",
                focus_topic="ops",
                signals=[],
                keywords=[],
                competitors=[],
                sources_ok=[],
                errors=["habr_api_ru:URLError:down"],
            )
            researcher_fail = NicheResearcher(
                ledger,
                config_path=cfg_path,
                api_client=api_fail,
                crawler=_FakeCrawler(fail_bundle),
                agy_runner=lambda *_a, **_kw: (1, "", "boom"),
                env={"NICHE_FINDER_API_TOKEN": "super-secret-tok"},
                now_fn=tick_clock,
            )
            res_fail = researcher_fail.tick()
            self.assertFalse(res_fail["ok"])
            self.assertEqual(res_fail["crawl_telemetry"]["source_health"], "failed")
            after_fail_state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(after_fail_state["last_crawl"]["job_id"], "job-tel-fail")
            self.assertEqual(after_fail_state["last_crawl"]["source_health"], "failed")

    def test_ceo_allowlist_and_prompt_parity_for_niche_research(self) -> None:
        perms_path = FACTORY_CFG / "permissions.json"
        perms = json.loads(perms_path.read_text(encoding="utf-8"))
        ceo_allow = perms["ceo"]["allow"]
        self.assertIn("command(factory-ctl niche-research)", ceo_allow)
        on_regex_rules = [r for r in ceo_allow if r.startswith("command(regex:^factory-ctl(")]
        self.assertEqual(len(on_regex_rules), 1)
        pattern = on_regex_rules[0][len("command(regex:") : -1]
        for good in (
            "factory-ctl --on bay-claw niche-research status",
            "factory-ctl --on bay-claw niche-research pause",
            "factory-ctl --on bay-claw niche-research resume",
            "factory-ctl --on bay-claw niche-research tick --dry-run",
            "factory-ctl --on bay-claw niche-research run --region ES",
        ):
            self.assertIsNotNone(re.fullmatch(pattern, good), f"expected match for {good}")
        for bad in (
            "factory-ctl --on bay-claw niche-research status; rm -rf /",
            "factory-ctl --on bay-claw niche-research status | cat",
            "factory-ctl --on bay-claw niche-research status && id",
            "factory-ctl --on bay-claw niche-research $(whoami)",
        ):
            self.assertIsNone(re.fullmatch(pattern, bad), f"expected reject for {bad}")

        ctl_src = (FACTORY_CFG / "lib" / "controller.py").read_text(encoding="utf-8")
        self.assertGreaterEqual(ctl_src.count('"command(factory-ctl niche-research)"'), 2)

        ceo_prompt = (FACTORY_CFG / "prompts" / "ceo.md").read_text(encoding="utf-8")
        self.assertIn("factory-ctl niche-research status|pause|resume|tick|run", ceo_prompt)

    def test_region_language_resolution_and_native_language_prompts(self) -> None:
        self.assertEqual(_resolve_region_language("RU"), ("ru", "Russian (Русский)"))
        self.assertEqual(_resolve_region_language("ES"), ("es", "Spanish (Español)"))
        self.assertEqual(_resolve_region_language("US"), ("en", "English"))
        self.assertEqual(
            _resolve_region_language("DE", {"code": "DE", "language": "de"}),
            ("de", "German (Deutsch)"),
        )
        self.assertEqual(
            _resolve_region_language("RU", {"language": "ru-RU"}),
            ("ru", "Russian (Русский)"),
        )
        self.assertEqual(
            _resolve_region_language("MX", {"language": "es-MX"}),
            ("es", "Spanish (Español)"),
        )
        self.assertEqual(
            _resolve_region_language("XX", {"language": "nl"}),
            ("nl", "native language (nl)"),
        )

        signals = _make_signals(3)

        ru_bundle = CrawlBundle(
            region_code="RU",
            focus_topic="152-FZ",
            signals=signals,
            keywords=[],
            competitors=[],
            sources_ok=[],
            errors=[],
        )
        ru_triage = _build_triage_prompt(ru_bundle)
        self.assertIn("Russian (Русский)", ru_triage)
        self.assertIn('language="ru"', ru_triage)
        ru_prompt = _build_neon_synthesis_prompt(
            bundle=ru_bundle,
            curated_signals=signals,
            triage_themes=[],
            region_context={"profile": {"code": "RU", "language": "ru", "currency": "RUB"}},
            max_opportunities=3,
        )
        self.assertIn("Russian (Русский)", ru_prompt)
        self.assertIn('"target_language_code": "ru"', ru_prompt)
        self.assertIn('"target_language_name": "Russian (Русский)"', ru_prompt)
        self.assertIn('"content_language": "ru"', ru_prompt)
        self.assertNotIn("Write all dossier fields in crisp English", ru_prompt)

        es_bundle = CrawlBundle(
            region_code="ES",
            focus_topic="VeriFactu",
            signals=signals,
            keywords=[],
            competitors=[],
            sources_ok=[],
            errors=[],
        )
        es_triage = _build_triage_prompt(es_bundle, region_language="es")
        self.assertIn("Spanish (Español)", es_triage)
        self.assertIn('language="es"', es_triage)
        es_prompt = _build_neon_synthesis_prompt(
            bundle=es_bundle,
            curated_signals=signals,
            triage_themes=[],
            region_context={"profile": {"code": "ES", "language": "es", "currency": "EUR"}},
            max_opportunities=3,
        )
        self.assertIn("Spanish (Español)", es_prompt)
        self.assertIn('"target_language_code": "es"', es_prompt)
        self.assertIn('"target_language_name": "Spanish (Español)"', es_prompt)
        self.assertIn('"content_language": "es"', es_prompt)
        self.assertNotIn("Write all dossier fields in crisp English", es_prompt)

        us_bundle = CrawlBundle(
            region_code="US",
            focus_topic="devtools",
            signals=signals,
            keywords=[],
            competitors=[],
            sources_ok=[],
            errors=[],
        )
        us_prompt = _build_neon_synthesis_prompt(
            bundle=us_bundle,
            curated_signals=signals,
            triage_themes=[],
            region_context={},
            max_opportunities=3,
        )
        self.assertIn('"target_language_code": "en"', us_prompt)
        self.assertIn('"target_language_name": "English"', us_prompt)
        self.assertIn('"content_language": "en"', us_prompt)

        de_bundle = CrawlBundle(
            region_code="DE",
            focus_topic="GoBD",
            signals=signals,
            keywords=[],
            competitors=[],
            sources_ok=[],
            errors=[],
        )
        de_triage = _build_triage_prompt(de_bundle, region_language="de")
        self.assertIn("German (Deutsch)", de_triage)
        self.assertIn('language="de"', de_triage)
        de_prompt = _build_neon_synthesis_prompt(
            bundle=de_bundle,
            curated_signals=signals,
            triage_themes=[],
            region_context={"profile": {"code": "DE", "language": "de"}},
            max_opportunities=3,
        )
        self.assertIn("German (Deutsch)", de_prompt)
        self.assertIn('"target_language_code": "de"', de_prompt)
        self.assertIn('"target_language_name": "German (Deutsch)"', de_prompt)
        self.assertIn('"content_language": "de"', de_prompt)
        self.assertNotIn("Write all dossier fields in crisp English", de_prompt)

        raw_opps = [
            {
                "title": "Opp without language",
                "slug": "opp-no-lang",
                "dossier": {"evidence_citations": [{"title": "s0", "url": signals[0]["url"]}]},
            }
        ]
        grounded_ru = _ground_and_validate_opportunities(
            raw_opps,
            crawled_signals=signals,
            max_opportunities=3,
            region_language="ru",
        )
        self.assertEqual(grounded_ru[0]["dossier"]["content_language"], "ru")

        grounded_de = _ground_and_validate_opportunities(
            raw_opps,
            crawled_signals=signals,
            max_opportunities=3,
            region_language="de-DE",
        )
        self.assertEqual(grounded_de[0]["dossier"]["content_language"], "de")

        grounded_default = _ground_and_validate_opportunities(
            raw_opps,
            crawled_signals=signals,
            max_opportunities=3,
        )
        self.assertEqual(grounded_default[0]["dossier"]["content_language"], "en")


if __name__ == "__main__":
    unittest.main()
