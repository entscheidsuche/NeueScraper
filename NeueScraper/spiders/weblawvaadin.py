# -*- coding: utf-8 -*-
import scrapy
import re
import copy
import logging
import json
from scrapy.http.cookies import CookieJar
import datetime
import random
# AENDERUNG: time fuer den Abstand der Heartbeats (siehe parse_trefferliste).
import time
from NeueScraper.spiders.basis import BasisSpider
from NeueScraper.pipelines import PipelineHelper as PH

logger = logging.getLogger(__name__)

# AENDERUNG: neue Ausnahme.
# WARUM: parse_document wirft sie, wenn die Textansicht kein Dokument liefert (siehe dort).
class DokumentFehlt(Exception):
	pass

class WeblawVaadinSpider(BasisSpider):
	
	custom_settings = {
        'COOKIES_ENABLED': True
    }

	TREFFERLISTE_URL='/le/UIDL/?v-uiId=0'
	# AENDERUNG: Adresse und Abstand des Heartbeats, Zeitpunkt des letzten Heartbeats.
	# WARUM: Die Vaadin-Oberflaeche verlangt alle 300 s ein Lebenszeichen (heartbeatInterval) und
	# verwirft eine Oberflaeche nach drei ausgebliebenen, also nach 15 Minuten - auch wenn in der
	# Zeit geblaettert wird. Der Scraper schickte keines; die Laeufe brachen deshalb nach gut
	# 15 Minuten mit einem KeyError beim Blaettern ab (14.11.2026 nach 1640, 22.12.2026 nach 1360
	# von 2205 Entscheiden). Der Heartbeat ist ein leerer POST an HEARTBEAT_URL; v-uiId=0 ist die
	# Oberflaeche der Suche, wie in TREFFERLISTE_URL. Antwort 200 = lebt, 404/410 = verworfen.
	HEARTBEAT_URL='/le/HEARTBEAT/?v-uiId=0'
	HEARTBEAT_ABSTAND=120
	letzter_heartbeat=0
	# AENDERUNG: Stand des Blaetterns (letzter gelesener Treffer, Gesamtzahl) fuer die Fehlermeldung
	# in parse_trefferliste.
	letzter_treffer=0
	gesamt_treffer="?"
	TREFFERLISTE_p1=b'\x1d[["0","com.vaadin.shared.ui.ui.UIServerRpc","resize",["793","1429","1429","793"]],["'
	TREFFERLISTE_p2=b'","com.vaadin.shared.ui.button.ButtonServerRpc","click",[{"metaKey":false, "altKey":false, "shiftKey":false, "ctrlKey":false, "relativeX":"10", "clientX":"728", "relativeY":"17", "clientY":"47", "button":"LEFT", "type":"1"}]]]'
	NEXTPAGE_p1=b'\x1d[["0","com.vaadin.shared.ui.ui.UIServerRpc","scroll",["535","0"]],["'
	NEXTPAGE_p2=b'","com.vaadin.shared.ui.orderedlayout.AbstractOrderedLayoutServerRpc","layoutClick",[{"metaKey":false, "altKey":false, "shiftKey":false, "ctrlKey":false, "relativeX":"66", "clientX":"284", "relativeY":"13", "clientY":"716", "button":"LEFT", "type":"8"},null]]]'
		
	reNum=re.compile(r' href="[^"]+">(?P<Num>[^<]+)</a>')
	reTreffer=re.compile(r'Resultat\s+(?P<von>\d+)-(?P<bis>\d+)\s+von\s+(?P<gesamt>\d+)')
	reKlammer=re.compile(r"^(?:<a[^>]+>)?\s*(?P<vor>[^\s(<][^(<]*[^\s(<])\s*(?:\((?P<in>[^)]+)\)\s*)?(?:</a>)?$")
	# AENDERUNG: zwei neue Muster fuer parse_document.
	# WARUM: reKeinDokument erkennt die Fehlerseite der Textansicht ("Authorization failure or document
	# not found in docstore"), die der Server mit Status 200 liefert. reTag entfernt die HTML-Tags, um
	# zu pruefen, ob ueberhaupt sichtbarer Text vorhanden ist.
	reKeinDokument=re.compile(r"not\s+found\s+in\s+docstore", re.IGNORECASE)
	reTag=re.compile(r"<[^>]*>")
	
	def generate_request(self):
		request=scrapy.Request(url=self.HOST+self.SUCHFORM.format(str(random.randint(1000000000000000,9999999999999999))), method="POST", callback=self.parse_suchform, errback=self.errback_httpbin)
		return request
	
	def __init__(self, ab=None, neu=None):
		super().__init__()
		self.neu=neu
		self.request_gen = [self.generate_request()]

	def parse_suchform(self, response):
		logger.info("parse_suchform response.status "+str(response.status))
		antwort=response.text
		logger.info("parse_suchform Rohergebnis "+str(len(antwort))+" Zeichen")
		logger.info("parse_suchform Rohergebnis: "+antwort[:30000])
		struktur=json.loads(antwort)
		antwort_uidl=struktur['uidl']
		struktur_uidl=json.loads(antwort_uidl)
		logger.debug("uidl: "+json.dumps(struktur_uidl))
		self.vaadin_key=struktur_uidl["Vaadin-Security-Key"]
		logger.info("Vaadin-Key: "+self.vaadin_key)
		state=struktur_uidl["state"]
		logger.debug("state: "+json.dumps(state))
		self.searchbutton=[i for i in state if "clickShortcutKeyCode" in state[i]][0]
		logger.info("searchbutton: "+str(self.searchbutton))
		self.contentid=[i for i in state if 'spacing' in state[i] and state[i]['spacing']==True and 'width' in state[i] and state[i]['width']=="100.0%"][0]
		logger.info("contentid: "+str(self.contentid))
		# AENDERUNG: Die Oberflaeche ist eben angelegt worden; ab jetzt laeuft die Frist fuer den Heartbeat.
		self.letzter_heartbeat=time.time()
		request=scrapy.Request(url=self.HOST+self.TREFFERLISTE_URL, headers=self.HEADER , method="POST", body=self.vaadin_key.encode('utf-8')+self.TREFFERLISTE_p1+str(self.searchbutton).encode("utf-8")+self.TREFFERLISTE_p2, callback=self.parse_trefferliste, errback=self.errback_httpbin)
		logger.info(b"Request: "+request.body)
		yield request
		

	def parse_trefferliste(self, response):
		logger.info("parse_trefferliste response.status "+str(response.status))
		antwort=response.text
		logger.info("parse_trefferliste Rohergebnis "+str(len(antwort))+" Zeichen")
		logger.info("parse_trefferliste Rohergebnis: "+antwort)
		
		struk=json.loads(antwort[8:])
		# Statt über die Hierarchie könnte man auch über types gehen alle Einträge haben type 1
		# AENDERUNG: Das Auslesen der Trefferliste steht in einem try-Block (die Zeilen darin sind
		# nur eingerueckt, sonst unveraendert).
		# WARUM: Liefert der Server statt der Trefferliste etwas anderes - etwa den Neuaufbau der
		# Oberflaeche, nachdem er die Sitzung verworfen hat -, fehlen die erwarteten Knoten. Bisher
		# endete das mit einem nackten "KeyError: '<Knotennummer>'" samt Traceback. Jetzt steht eine
		# lesbare Fehlermeldung im Log, die sagt, bis wohin der Lauf gekommen ist.
		try:
			members=struk[0]['hierarchy'][str(self.contentid)]
			logger.info("members "+json.dumps(members))
			children_last_member=struk[0]['hierarchy'][members[-1]]
			weiterkey="0"
			treffer=""
			for i in children_last_member:
				if 'text' in struk[0]['state'][i]:
					treffer += struk[0]['state'][i]['text']
				# Weiterkey finden - aber nicht versehentlich den Zurückkey nehmen
				if 'registeredEventListeners' in struk[0]['state'][i] and int(weiterkey)<int(i):
					weiterkey=i
		except (KeyError, IndexError, TypeError) as e:
			logger.error("Fehler: Der Server hat statt der Trefferliste etwas anderes geliefert ("+str(len(antwort))+" Zeichen, "+type(e).__name__+" "+str(e)+"); vermutlich hat er die Sitzung verworfen. Lauf abgebrochen nach Treffer "+str(self.letzter_treffer)+" von "+str(self.gesamt_treffer)+".")
			return
		logger.info("Treffer: "+treffer+", weiterkey: "+weiterkey)
		tm=self.reTreffer.search(treffer)
		if tm is None:
			# AENDERUNG: Fehlermeldung nennt jetzt, dass und wo der Lauf endet (bisher nur "Treffer nicht erkannt: ...").
			logger.error("Fehler: Trefferzeile nicht erkannt ('"+treffer+"'). Lauf abgebrochen nach Treffer "+str(self.letzter_treffer)+" von "+str(self.gesamt_treffer)+".")
		else:
			vonTreffer=tm.group("von")
			bisTreffer=tm.group("bis")
			gesamtTreffer=tm.group("gesamt")
			# AENDERUNG: Stand merken (fuer die Fehlermeldungen oben).
			self.letzter_treffer=int(bisTreffer)
			self.gesamt_treffer=gesamtTreffer
			for entscheid in range(1,len(members)-1):
				item=self.lese_entscheid(struk,members[entscheid])
				if item:
					if 'HTMLUrls' in item and item['HTMLUrls'][0]:
						# AENDERUNG: Das Dokument wird per POST mit den Vaadin-Startparametern (DOKFORM des
						# Spiders) aus der Textansicht geholt, bisher per GET von der Download-Adresse.
						# WARUM: Der Download-Bereich des Servers liefert seit Herbst 2026 fuer jede Adresse
						# 200 mit 0 Zeichen. Der Text steht in der Textansicht (/le/cache/?leid=...); sie
						# antwortet nur auf diesen POST mit dem Inhalt (JSON), auf ein GET mit der leeren
						# Vaadin-Huelle. Die Zufallszahl ist wie bei SUCHFORM der Fenstername (v-wn).
						request = scrapy.Request(url=item['HTMLUrls'][0]+self.DOKFORM.format(str(random.randint(1000000000000000,9999999999999999))), method="POST", headers=self.HEADER, callback=self.parse_document, errback=self.errback_httpbin, meta={'item': item})
						yield request
					else:
						yield item
				
			if int(bisTreffer)<int(gesamtTreffer):
				# AENDERUNG: Heartbeat mitschicken, wenn der letzte laenger als HEARTBEAT_ABSTAND her ist.
				# WARUM: siehe HEARTBEAT_URL. Er haengt am Blaettern, weil dort ohnehin alle paar
				# Sekunden ein Aufruf entsteht; ein eigener Zeitgeber ist nicht noetig. dont_filter,
				# weil die Adresse jedes Mal dieselbe ist und Scrapy sie sonst als Dublette verwirft.
				# Antwortet der Server mit 404/410 (Oberflaeche verworfen), landet das ueber
				# errback_httpbin als Fehler im Log und im Fehlerzaehler.
				if time.time()-self.letzter_heartbeat>self.HEARTBEAT_ABSTAND:
					self.letzter_heartbeat=time.time()
					yield scrapy.Request(url=self.HOST+self.HEARTBEAT_URL, headers=self.HEADER, method="POST", callback=self.parse_heartbeat, errback=self.errback_httpbin, dont_filter=True)
				request=scrapy.Request(url=self.HOST+self.TREFFERLISTE_URL, headers=self.HEADER , method="POST", body=self.vaadin_key.encode('utf-8')+self.NEXTPAGE_p1+weiterkey.encode("utf-8")+self.NEXTPAGE_p2, callback=self.parse_trefferliste, errback=self.errback_httpbin)
				logger.info("Hole jetzt die Treffer nach "+bisTreffer)
				logger.info(request.body)
				yield request
			else:
				logger.info("Fertig nach "+gesamtTreffer)

	# AENDERUNG: neue Funktion.
	# WARUM: Antwort auf den Heartbeat (siehe HEARTBEAT_URL). Bei Erfolg ist sie leer; hier wird nur protokolliert.
	def parse_heartbeat(self, response):
		logger.info("Heartbeat response.status "+str(response.status))

	def parse_document(self, response):
		logger.info("parse_document response.status "+str(response.status))
		antwort=response.text
		logger.info("parse_document Rohergebnis "+str(len(antwort))+" Zeichen")
		logger.info("parse_document Rohergebnis: "+antwort[:20000])
		
		item=response.meta['item']
		# AENDERUNG: Die Antwort ist jetzt die Vaadin-Antwort der Textansicht (JSON), nicht mehr das
		# HTML selbst. Das Dokument steht im Zustandsknoten mit contentMode 'RAW'; dessen Nummer
		# wechselt von Dokument zu Dokument, deshalb wird nach dem Inhaltsmodus gesucht.
		# WARUM: siehe parse_trefferliste (Download-Bereich liefert nichts mehr).
		# Gibt es kein Dokument, wird ein Fehler geworfen und NICHTS gespeichert:
		#  - Antwort ist kein Vaadin-JSON oder enthaelt keinen RAW-Knoten,
		#  - der Server meldet "document not found in docstore" (kommt mit Status 200),
		#  - das HTML enthaelt keinen sichtbaren Text.
		# Bisher wurde in so einem Fall ein leeres HTML gespeichert und ersetzte einen vorhandenen Text.
		# self.fehler wird hochgezaehlt (wie in errback_httpbin), damit das Scrapelog 'fehlerfrei=False'
		# traegt und der Konsolidierer wegen eines nicht geholten Dokuments nichts loescht.
		num=item['Num'] if 'Num' in item else '?'
		html=None
		try:
			state=json.loads(json.loads(antwort)['uidl'])['state']
			kandidaten=[state[i]['text'] for i in state if isinstance(state[i], dict) and state[i].get('contentMode')=='RAW' and isinstance(state[i].get('text'), str)]
			if kandidaten:
				html=max(kandidaten, key=len)
		except Exception as e:
			self.fehler += 1
			raise DokumentFehlt("Kein Dokument für "+num+": Antwort der Textansicht nicht lesbar ("+repr(e)+"), URL "+response.url)
		if html is None:
			self.fehler += 1
			raise DokumentFehlt("Kein Dokument für "+num+": Antwort der Textansicht enthält keinen Dokumenttext, URL "+response.url)
		if self.reKeinDokument.search(html):
			self.fehler += 1
			raise DokumentFehlt("Kein Dokument für "+num+": Server meldet 'document not found in docstore', URL "+response.url)
		if not re.search(r"\w", self.reTag.sub(" ", html)):
			self.fehler += 1
			raise DokumentFehlt("Kein Dokument für "+num+": Dokument ohne sichtbaren Text ("+str(len(html))+" Zeichen HTML), URL "+response.url)
		logger.info("parse_document Dokument "+num+": "+str(len(html))+" Zeichen HTML")
		PH.write_html(html, item, self)
		yield(item)
	
		
	def lese_hierarchie(self, struk,obj,hierarchie):
		logger.debug("Hole "+hierarchie+" von "+str(obj))
		trail=str(obj)
		for p in hierarchie.split("-"):
			if obj in struk[0]['hierarchy'] and len(struk[0]['hierarchy'][obj])>int(p):
				obj=struk[0]['hierarchy'][obj][int(p)]
				trail+="["+p+"]->"+str(obj)
			else:
				if obj in struk[0]['hierarchy']:
					logger.warning("Fehler beim Hierarchietrail "+trail+" beim Pfad "+hierarchie+".  Objekt "+str(obj)+" hat nur "+str(len(struk[0]['hierarchy'][obj]))+" Elemente so dass "+str(obj)+"["+p+"] ins Leere geht.")
				else:
					logger.error("Hierarchiefehler: "+hierarchie+" (bislang "+trail+") deutet auf "+str(obj)+", welches nicht in der Hierarchie enthalten ist.")
				break
		return obj
	
	def lese_text(self,struk,los,hierarchie,pfad='text'):
		trail="lese_text für "+str(los)+"["+hierarchie+"]"
		obj=self.lese_hierarchie(struk,los,hierarchie)
		knoten=struk[0]['state'][obj]
		trail+="="+str(obj)+"/"+pfad+", welches folgenden Objektbaum hat: "+json.dumps(knoten)
		logger.debug(trail)
		trail+="\n["+str(obj)+"]"
		for p in pfad.split("/"):
			if p in knoten:
				knoten=knoten[p]
				trail+="/"+p
			else:
				logger.warning(trail+" '"+p+"' nicht gefunden, dort gibt es nur folgende Objekte: "+json.dumps(knoten))
				return ""
		logger.info(trail+": "+json.dumps(knoten))
		return knoten.strip()
		
	def lese_alle_metadaten(self, struk, los):
		knoten=self.hole_alle_knoten(struk, los)
		ergebnis={}
		for k in knoten:
			if k in struk[0]['state']:
				obj=struk[0]['state'][k]
				if 'description' in obj:
					d=obj['description']
					name=d.split(": ")[0]
					if 'text' in obj:
						ergebnis[name]=obj['text'].strip()
					else:
						ergebnis[name]=''
		return ergebnis
				
		
		
	def hole_alle_knoten(self,struk, los):
		knoten=[los]
		if los in struk[0]['hierarchy']:
			for kind in struk[0]['hierarchy'][los]:
				knoten+=self.hole_alle_knoten(struk,kind)
		else:
			logger.error("Knoten '"+los+"' nicht in Hierarchie")
		return knoten
			
		
		
		
		
