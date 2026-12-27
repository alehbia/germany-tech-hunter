import json
import tempfile
import unittest
from pathlib import Path
from datetime import datetime,timezone
from email.utils import formatdate
from urllib.error import HTTPError
from email.message import Message
from urllib.parse import parse_qs,urlsplit
from news_sources import classify_news,parse_gdelt,GDELT_URL,public_link
import offer_store as store
import offer_worker as worker

NOW=int(datetime(2026,12,27,19,0,tzinfo=timezone.utc).timestamp())
SRC={"name":"Test","country":"DE","url":"https://news.example.org/rss","kind":"news","interval":3600}
GD={"name":"GDELT","country":"DE","url":GDELT_URL,"kind":"gdelt","interval":3600}
def rec(title,summary="",kind="news",country="DE"):
    return {"title":title,"summary":summary,"kind":kind,"country":country,
            "url":"https://news.example.org/1","published":NOW,"source":"Test","fields":{}}
def gdelt(country="Germany",language="German",title="Stadt verschenkt alte Laptops",url="https://news.example.org/1"):
    return json.dumps({"articles":[{"sourcecountry":country,"language":language,"title":title,
                   "url":url,"seendate":"20261227T190000Z"}]}).encode()
def rss(title):
    from xml.sax.saxutils import escape
    return (f'<rss><channel><item><title>{escape(title)}</title><link>https://news.example.org/1</link>'
            f'<pubDate>{formatdate(NOW,usegmt=True)}</pubDate></item></channel></rss>').encode()

class NewsTest(unittest.TestCase):
    def test_free_mention_not_guaranteed(self):
        item=classify_news(rec("Stadt verschenkt alte Computer"),20)
        self.assertIn("возможной",item["headline"])
        self.assertNotIn("price_eur",item)
    def test_auction(self):
        item=classify_news(rec("Auktion ausgemusterter Notebooks"),20)
        self.assertIn("Итоговая стоимость",item["detail"])
    def test_reuse(self):
        item=classify_news(rec("Ausgemusterte Computer zur Abgabe"),20)
        self.assertIsNotNone(item)
    def test_news_false_positive(self):
        for name in ("Neue Laptop-Modelle angekündigt","Polizei warnt vor Betrug bei Laptop-Kauf",
                     "Spendenaufruf: gebrauchte Laptops gesucht","Kostenlose Entsorgung alter Computer",
                     "Gewinnspiel: Laptop zu verschenken","Ausgemusterte Computer bereits vergeben"):
            with self.subTest(name=name):
                self.assertIsNone(classify_news(rec(name),20))
    def test_budget(self):
        self.assertIsNone(classify_news(rec("Laptops im Lagerverkauf 99 €"),20))
        item=classify_news(rec("Auktion Laptop 10 €"),20)
        self.assertIn("не подтверждённая цена",item["detail"])
    def test_no_other_country(self):
        self.assertIsNone(classify_news(rec("Computer zu verschenken",country="AT"),20))
    def test_condition(self):
        result=classify_news(rec("Fundtruhe: altes ThinkPad",kind="fundtruhe"),20)
        self.assertIn("документ о праве",result["detail"])
        self.assertIn("самовывоз",result["detail"])
    def test_mastodon_summary(self):
        result=classify_news(rec("Neuer Artikel","Notebook-Display Lenovo",kind="fundtruhe"),20)
        self.assertIsNotNone(result)
    def test_restricted(self):
        result=classify_news(rec("Verein verschenkt alte Laptops an Bedürftige"),20)
        self.assertIn("ограничения",result["detail"])
    def test_gdelt_query(self):
        query=parse_qs(urlsplit(GDELT_URL).query)["query"][0]
        self.assertIn("sourcecountry:germany",query)
        self.assertIn("sourcelang:german",query)
    def test_gdelt_parse(self):
        result=parse_gdelt(gdelt(),GD)
        self.assertEqual(len(result),1)
        self.assertEqual(result[0]["published"],NOW)
        self.assertIn("GDELT",classify_news(result[0],20)["warn"])
    def test_gdelt_country_language(self):
        self.assertEqual(parse_gdelt(gdelt(country="Austria"),GD),[])
        self.assertEqual(parse_gdelt(gdelt(language="French"),GD),[])
    def test_gdelt_malformed(self):
        with self.assertRaises(ValueError):
            parse_gdelt(b"Invalid request",GD)
    def test_bad_links(self):
        for url in ("http://example.org/a","https://127.0.0.1/a","https://a.internal/a",
                    "https://user:pass@example.org/a","javascript:alert(1)"):
            self.assertIsNone(public_link(url))
    def test_same_news_url_dedup(self):
        self.assertEqual(classify_news(rec("Computer verschenken"),20)["id"],
                         classify_news(rec("Alte Computer verschenken",kind="gdelt"),20)["id"])

class Integration(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.old=store.DB
        store.DB=str(Path(self.tmp.name)/"test.db")
        store.init()
    def tearDown(self):
        store.DB=self.old
        self.tmp.cleanup()
    def test_news_rss(self):
        config={"mode":"tech","sources":[SRC]}
        fetch=lambda *_:(rss("Stadt verschenkt alte Computer"),"","")
        self.assertEqual(worker.scan(config,20,NOW,fetch),1)
        self.assertEqual(store.stats()["pending"],1)
        self.assertEqual(store.source(SRC["url"])["next_at"],NOW+3600)
        self.assertEqual(worker.scan(config,20,NOW+3601,fetch),0)
    def test_gdelt_worker(self):
        config={"mode":"tech","sources":[GD]}
        self.assertEqual(worker.scan(config,20,NOW,lambda *_:(gdelt(),"","")),1)
    def test_429_wait(self):
        def limited(*_):
            h=Message(); h["Retry-After"]="7200"
            raise HTTPError(GDELT_URL,429,"Too many requests",h,None)
        self.assertEqual(worker.scan({"mode":"tech","sources":[GD]},20,NOW,limited),0)
        self.assertEqual(store.source(GDELT_URL)["next_at"],NOW+7200)
    def test_expired_index(self):
        self.assertEqual(worker.scan({"mode":"tech","sources":[GD]},20,NOW+8*86400,
                                      lambda *_:(gdelt(),"","")),0)
if __name__=="__main__":
    unittest.main()
