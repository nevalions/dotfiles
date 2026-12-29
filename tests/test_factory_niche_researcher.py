from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
FACTORY_CFG = ROOT / "factory/.config/factory"
if str(FACTORY_CFG) not in sys.path:
    sys.path.insert(0, str(FACTORY_CFG))

from lib.ledger import FactoryLedger  # noqa: E402
from lib.niche_researcher import (  # noqa: E402
    CrawlBundle,
    NicheResearcher,
    NicheResearcherConfig,
    SuperCrawler,
    _ground_and_validate_opportunities,
    consume_research_wake_marker,
    has_research_wake_marker,
    load_niche_researcher_config,
    save_niche_researcher_config,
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

    def test_super_crawler_proxy_fallback_and_crawl_telemetry(self) -> None:
        import urllib.error

        direct_calls: list[str] = []
        proxy_calls: list[str] = []

        def failing_direct(url: str, _timeout: float) -> bytes:
            direct_calls.append(url)
            if "api.github.com" in url:
                raise urllib.error.URLError("direct egress blocked")
            if "habr.com" in url:
                return json.dumps(
                    {
                        "articleRefs": {
                            "1": {
                                "titleHtml": "Habr test signal",
                                "statistics": {"score": 15, "commentsCount": 4, "readingCount": 500},
                            }
                        }
                    }
                ).encode("utf-8")
            raise urllib.error.URLError("simulated source offline")

        def ok_proxy(url: str, proxy_url: str, _timeout: float) -> bytes:
            proxy_calls.append(f"{proxy_url}|{url}")
            if "api.github.com" in url:
                return json.dumps(
                    {
                        "items": [
                            {
                                "full_name": "indie/ru-tool",
                                "html_url": "https://github.com/indie/ru-tool",
                                "stargazers_count": 120,
                                "open_issues_count": 14,
                                "description": "Automation CLI",
                            }
                        ]
                    }
                ).encode("utf-8")
            raise urllib.error.URLError("still offline")

        crawler = SuperCrawler(
            timeout_s=5.0,
            fetch_fn=failing_direct,
            proxy_url="socks5h://100.64.0.2:1080",
            proxy_fetch_fn=ok_proxy,
        )
        bundle = crawler.crawl(region_code="RU", focus_topic="automation")
        self.assertTrue(bundle.proxy_fallback_used)
        self.assertIn("github_competitors", bundle.proxy_fallback_sources or [])
        self.assertIn("habr_api_ru", bundle.sources_ok)
        self.assertIn("github_competitors", bundle.sources_ok)
        self.assertTrue(any("github.com/indie/ru-tool" in s["url"] for s in bundle.signals))
        self.assertTrue(len(proxy_calls) >= 1)

    def test_hq_snapshot_includes_niche_researcher_summary_and_tokens(self) -> None:
        from lib.hq_snapshot import build_hq_snapshot
        from lib.niche_researcher import summarize_niche_researcher_state

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ledger = FactoryLedger(db_path=root / "state.db")
            ledger.record_token_usage(
                lane_id="rj_abc123",
                scope="niche_researcher",
                runtime="agy",
                role="neon_researcher",
                model="gemini-4-neon-xhigh",
                input_tokens=4200,
                output_tokens=1800,
                reasoning_tokens=3100,
                api_calls=1,
                cost_usd=0.042,
                source="agy_stream_json",
            )
            cfg_path = root / "niche-researcher.json"
            save_niche_researcher_config(
                NicheResearcherConfig(
                    enabled=True,
                    default_region="RU",
                    wake_file=str(root / "wake.json"),
                    state_file=str(root / "state.json"),
                ),
                config_path=cfg_path,
            )
            summary = summarize_niche_researcher_state(
                ledger,
                config_path=cfg_path,
                env={"NICHE_FINDER_API_TOKEN": "tok-1"},
            )
            self.assertTrue(summary["enabled"])
            self.assertEqual(summary["synthesis_model"], "gemini-4-neon-xhigh")
            self.assertEqual(summary["token_usage"]["input_tokens"], 4200)
            self.assertEqual(summary["token_usage"]["reasoning_tokens"], 3100)
            self.assertAlmostEqual(summary["token_usage"]["cost_usd"], 0.042, places=6)

            snap = build_hq_snapshot(
                beads_snapshot={"issues": [], "status_counts": {}, "errors": {}},
                lanes=[],
                releases=[],
                events=[],
                alerts=[],
                stats_report=None,
                niche_researcher_summary=summary,
            )
            self.assertIn("niche_researcher", snap)
            self.assertEqual(snap["niche_researcher"]["default_region"], "RU")
            self.assertEqual(snap["niche_researcher"]["token_usage"]["records"], 1)

    def test_ceo_permissions_allow_readonly_niche_research_status_only(self) -> None:
        import re

        perms = json.loads((FACTORY_CFG / "permissions.json").read_text(encoding="utf-8"))
        allow = perms["ceo"]["allow"]
        self.assertIn("command(factory-ctl niche-research status)", allow)
        regex_rules = [
            r[len("command(regex:") : -1]
            for r in allow
            if r.startswith("command(regex:^factory-ctl") and r.endswith(")")
        ]
        self.assertEqual(len(regex_rules), 1)
        pat = re.compile(regex_rules[0])
        self.assertIsNotNone(pat.fullmatch("factory-ctl --on bay-claw niche-research status --remote"))
        self.assertIsNone(pat.fullmatch("factory-ctl --on bay-claw niche-research run --region RU"))
        self.assertIsNone(pat.fullmatch("factory-ctl --on bay-claw niche-research init --enable"))


if __name__ == "__main__":
    unittest.main()
