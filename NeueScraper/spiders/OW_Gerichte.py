# -*- coding: utf-8 -*-
import scrapy
import copy
import logging
import json
import re
# AENDERUNG: html und urllib.parse fuer die Adresse der Textansicht (siehe lese_entscheid).
import html as htmlmodul
import urllib.parse
from NeueScraper.pipelines import PipelineHelper as PH
from NeueScraper.spiders.weblawvaadin import WeblawVaadinSpider

logger = logging.getLogger(__name__)

class OW_Gerichte(WeblawVaadinSpider):
	name = 'OW_Gerichte'
	
	SUCHFORM='/le/?v-browserDetails=1&theme=le3themeAR&v-sh=900&v-sw=1440&v-cw=1439&v-ch=793&v-curdate=1609113076640&v-tzo=-60&v-dstd=60&v-rtzo=-60&v-dston=false&v-vw=1439&v-vh=0&v-loc=http://rechtsprechung.ow.ch/le/&v-wn=le-3449-0.{}&v-1609113076640='
	# AENDERUNG: neue Konstante DOKFORM.
	# WARUM: Vaadin-Startparameter fuer den Abruf eines Dokuments aus der Textansicht (/le/cache/).
	# Sie werden in WeblawVaadinSpider.parse_trefferliste an die Dokument-Adresse angehaengt;
	# {} ist wie bei SUCHFORM die Zufallszahl im Fensternamen.
	DOKFORM='&v-browserDetails=1&theme=le3themeOW&v-sh=900&v-sw=1440&v-cw=1439&v-ch=793&v-curdate=1609113076640&v-tzo=-60&v-dstd=60&v-rtzo=-60&v-dston=false&v-vw=1439&v-vh=0&v-wn=le-3449-0.{}&v-1609113076640='
	# AENDERUNG: neues Muster fuer den Titel-Link eines Treffers.
	# WARUM: Der Link zeigt auf die Textansicht des Entscheids (/le/cache/?leid=...).
	reCacheLink=re.compile(r'href="(?P<url>[^"]*/le/cache/\?[^"]*)"')
	HOST ="http://rechtsprechung.ow.ch"
	HEADER = {
		"Content-Type": "text/plain;charset=utf-8",
		"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:84.0) Gecko/20100101 Firefox/84.0",
		"Referer": "http://rechtsprechung.ow.ch/le/",
		"Origin": "http://rechtsprechung.ow.ch"}
		
	def lese_entscheid(self, struk,entscheid):
		item={}
		abstract=self.lese_text(struk,entscheid,"0-0")
		num=self.lese_text(struk,entscheid,"1")
		html=self.lese_text(struk,entscheid,"3-1-0","resources/href/uRL")
		meta=self.lese_alle_metadaten(struk,entscheid)
		logger.info("Entscheid "+num+", "+abstract+", "+json.dumps(meta))
		if html[-4:]!=".htm":
			logger.warning("kein HTML hinterlegt ("+html+"). Ignoriere den Entscheid "+num+", "+abstract+", "+json.dumps(meta))
			return None
		else:
			# AENDERUNG: Dokument-Adresse ist die Textansicht aus dem Titel-Link, nicht mehr der
			# "Original"-Link (/download/entscheide/...).
			# WARUM: Der Download-Bereich liefert fuer jede Adresse 200 mit 0 Zeichen; dadurch wurden
			# alle OW-Entscheide als leeres HTML gespeichert. Aus dem Titel-Link werden authuser
			# (gilt nur fuer die Sitzung) und id entfernt und der Sprunganker (#lehit) abgeschnitten,
			# damit die Adresse - sie steht als URL im Dokument-JSON - von Lauf zu Lauf gleich bleibt.
			# Der Abruf funktioniert ohne diese Angaben. Fehlt der Link, wird der Entscheid nicht
			# gespeichert und als Fehler gezaehlt (kein Loeschen durch den Konsolidierer).
			link=self.reCacheLink.search(num)
			leid=None
			if link:
				teile=urllib.parse.urlsplit(htmlmodul.unescape(link.group('url')))
				parameter=[(k,v) for k,v in urllib.parse.parse_qsl(teile.query, keep_blank_values=True) if k not in ('authuser','id')]
				leid=[v for k,v in parameter if k=='leid']
			if not leid or not leid[0]:
				self.fehler += 1
				logger.error("kein Link auf die Textansicht gefunden. Ignoriere den Entscheid "+num+", "+abstract+", "+json.dumps(meta))
				return None
			item['HTMLUrls']=[self.HOST+teile.path+"?"+urllib.parse.urlencode(parameter)]
			klammerNum=self.reKlammer.search(num)
			if klammerNum:
				item['Num']=klammerNum.group('vor')
				if klammerNum.group('in'):
					item['Num2']=klammerNum.group('in')
				if('Datum letzter Änderung') in meta:
					item['PDatum']=self.norm_datum(meta['Datum letzter Änderung'])
				if('Dokumentsprache') in meta:
					item['Sprache']=meta['Dokumentsprache']
				if abstract:
					item['Abstract']=abstract
				item['Signatur'], item['Gericht'], item['Kammer'] = self.detect("","",item['Num'])
				return item
			else:
				logger.warning("Geschäftsnummer nicht erkannt in: "+num)
				return None
