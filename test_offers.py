import os
import tempfile
import unittest
from decimal import Decimal
from email.message import EmailMessage
from email.utils import formatdate
from urllib.error import HTTPError
from email.message import Message
from pathlib import Path

import offer_logic as logic
import offer_store as store
import offer_worker as worker
from classified_mail import parse_email,listing_url

NOW=1798396000
SOURCE={"name":"Test","url":"https://www.example.org/rss","country":"DE"}

def record(title,summary="",country="DE",fields=None):
    return {"title":title,"summary":summary,"country":country,"source":"Test",
            "url":"https://example.org/deal/1","published":NOW,"fields":fields or {}}

def rss(title):
    from xml.sax.saxutils import escape
    return (f'<rss version="2.0"><channel><item><title>{escape(title)}</title>'
            f'<link>https://www.example.org/deal/1?utm_source=x</link><pubDate>{formatdate(NOW,usegmt=True)}</pubDate>'
            '</item></channel></rss>').encode()

class LogicTest(unittest.TestCase):
    def test_exact_discount(self):
        offer=logic.discount_offer(record("Laptop 10,00 € statt 100 €"),90)
        self.assertEqual(offer["discount_pct"],"90.00")
    def test_percent_only(self):
        self.assertIsNone(logic.discount_offer(record("90% Rabatt auf alles")))
    def test_up_to(self):
        self.assertIsNone(logic.discount_offer(record("Bis zu 90% — 10 € statt 100 €")))
    def test_threshold(self):
        self.assertIsNone(logic.discount_offer(record("21 € statt 100 €")))
        self.assertIsNotNone(logic.discount_offer(record("20 € statt 100 €")))
    def test_currency(self):
        self.assertIsNone(logic.discount_offer(record("10 € statt 100 zł")))
    def test_price_fields(self):
        result=logic.discount_offer(record("Produkt",fields={"price":"19,99","oldprice":"199,90"}))
        self.assertIn("90.0%",result["headline"])
    def test_polish(self):
        self.assertIsNotNone(logic.discount_offer(record("Towar 5 zł zamiast 50 zł",country="PL")))
    def test_parse_price(self):
        self.assertEqual(logic.parse_price("1.234,56 €"),(Decimal("1234.56"),"EUR"))
        self.assertEqual(logic.parse_price("£1,234.56"),(Decimal("1234.56"),"GBP"))
    def test_shipping_not_discount(self):
        self.assertIsNone(logic.discount_offer(record("Free shipping 90% off")))
    def test_gift(self):
        self.assertIsNotNone(logic.gift_offer(record("Free sample of cream")))
    def test_gift_purchase(self):
        self.assertIn("покупка",logic.gift_offer(record("Gift with purchase"))["detail"])
    def test_gift_registration(self):
        self.assertIn("регистрация",logic.gift_offer(record("Free sample","Register on website"))["detail"])
    def test_gift_not_shipping(self):
        self.assertIsNone(logic.gift_offer(record("Free shipping")))
    def test_gift_not_contest(self):
        self.assertIsNone(logic.gift_offer(record("Win a free gift")))
    def test_specialist_gift(self):
        r=record("Free shampoo")
        r["gift_specialist"]=True
        self.assertIsNotNone(logic.gift_offer(r))
        r["title"]="Free delivery"
        self.assertIsNone(logic.gift_offer(r))
    def test_tech(self):
        result=logic.tech_offer(record("Laptop defekt 10 €"))
        self.assertIn("неисправность",result["detail"])
        self.assertEqual(result["price_eur"],"10")
        self.assertIsNone(logic.tech_offer(record("Laptop defekt 100 €")))
        self.assertIsNone(logic.tech_offer(record("Laptop defekt 10 €",country="FR")))
    def test_free_tech(self):
        self.assertEqual(logic.tech_offer(record("Computer zu verschenken"))["price_eur"],"0")
    def test_tech_accessory(self):
        self.assertIsNone(logic.tech_offer(record("Hülle für Tablet 5 €")))
    def test_rss(self):
        result=logic.parse_feed(rss("Laptop 10 € statt 100 €"),SOURCE)
        self.assertEqual(len(result),1)
        self.assertEqual(result[0]["published"],NOW)
        self.assertEqual(result[0]["url"],"https://www.example.org/deal/1")
    def test_xml_attack(self):
        with self.assertRaises(ValueError):
            logic.parse_feed(b'<!DOCTYPE rss [<!ENTITY x "x">]><rss>&x;</rss>',SOURCE)
    def test_atom(self):
        raw=b'<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>Test</title><link href="https://example.org/1"/><updated>2026-12-27T18:00:00Z</updated></entry></feed>'
        self.assertEqual(len(logic.parse_feed(raw,SOURCE)),1)
    def test_url(self):
        self.assertIsNone(logic.safe_url("https://example.org.evil.net/1","example.org"))

class MailTests(unittest.TestCase):
    def mail(self,sender="alerts@kleinanzeigen.de",title="Laptop defekt 10 €",auth=None):
        msg=EmailMessage()
        msg["From"]=sender
        msg["Date"]=formatdate(NOW,usegmt=True)
        msg["Subject"]="Neue Anzeigen: Laptop defekt"
        if auth: msg["Authentication-Results"]=auth
        msg.set_content("Test")
        msg.add_alternative(f'<a href="https://www.kleinanzeigen.de/s-anzeige/laptop/123-45-67">{title}</a>',subtype="html")
        return msg.as_bytes()
    def test_mail_price(self):
        result=parse_email(self.mail(),20,NOW)
        self.assertEqual(len(result),1)
        self.assertEqual(result[0]["price_eur"],"10")
    def test_mail_unknown(self):
        self.assertIn("нет цены",parse_email(self.mail(title="Laptop defekt"),20,NOW)[0]["detail"])
    def test_mail_spoof_domain(self):
        self.assertEqual(parse_email(self.mail("alerts@kleinanzeigen.de.evil.net"),20,NOW),[])
    def test_mail_explicit_failure(self):
        self.assertEqual(parse_email(self.mail(auth="mail.example; dkim=fail"),20,NOW),[])
    def test_direct_listing(self):
        self.assertIsNone(listing_url("https://www.kleinanzeigen.de/redirect?url=https://evil.net"))

class StoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.old=store.DB
        store.DB=str(Path(self.tmp.name)/"test.db")
        store.init()
    def tearDown(self):
        store.DB=self.old
        self.tmp.cleanup()
    def test_dedup_pending(self):
        offer=logic.classify(record("10 € statt 100 €"),"discount",80)
        self.assertTrue(store.enqueue(offer,NOW))
        self.assertFalse(store.enqueue(offer,NOW))
        self.assertEqual(len(store.next_batch(NOW,100)),1)
        self.assertEqual(len(store.next_batch(NOW,100)),0)
        store.mark_sent(offer["id"])
        self.assertEqual(store.stats()["sent"],1)
    def test_limit_queue(self):
        offer=logic.classify(record("15 € statt 100 €"),"discount",80)
        store.enqueue(offer,NOW)
        self.assertEqual(store.next_batch(NOW,100,mode="discount",threshold=90),[])
        self.assertEqual(len(store.next_batch(NOW,100,mode="discount",threshold=80)),1)
    def test_rss_scan_interval(self):
        calls=[]
        def fetch(src,state):
            calls.append(src)
            return rss("10 € statt 100 €"),"etag",""
        config={"mode":"discount","sources":[SOURCE]}
        self.assertEqual(worker.scan(config,80,NOW,fetch),1)
        self.assertEqual(worker.scan(config,80,NOW+10,fetch),0)
        self.assertEqual(len(calls),1)
        self.assertEqual(worker.scan(config,80,NOW+901,fetch),0)
        self.assertEqual(len(calls),2)
    def test_429(self):
        def fetch(src,state):
            h=Message()
            h["Retry-After"]="7200"
            raise HTTPError(src["url"],429,"Limited",h,None)
        self.assertEqual(worker.scan({"mode":"gift","sources":[SOURCE]},80,NOW,fetch),0)
        self.assertEqual(store.source(SOURCE["url"])["next_at"],NOW+7200)
    def test_freshness(self):
        self.assertEqual(worker.scan({"mode":"discount","sources":[SOURCE]},80,NOW+3*86400,lambda *_:(rss("10 € statt 100 €"),"","")),0)

if __name__=="__main__":
    unittest.main()
