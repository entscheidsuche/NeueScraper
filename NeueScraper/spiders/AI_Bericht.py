# -*- coding: utf-8 -*-
import scrapy
import re
import copy
import logging
import json
from scrapy.http.cookies import CookieJar
import datetime
from NeueScraper.spiders.basis import BasisSpider
from NeueScraper.pipelines import PipelineHelper as PH

logger = logging.getLogger(__name__)


class AI_Bericht(BasisSpider):
	name = 'AI_Bericht'

	URL1='https://www.ai.ch/themen/staat-und-recht/veroeffentlichungen/verwaltungs-und-gerichtsentscheide'
	# URL2 gibt es seit dem Umbau von www.ai.ch (November 2026) nicht mehr (404). Von dort kamen die
	# Baende "Gerichtsentscheide 2021" bis "2025". Der Aufruf bleibt vorerst stehen: Solange er
	# scheitert, gilt der Lauf als nicht fehlerfrei und der Konsolidierer loescht diese Baende nicht.
	URL2='https://www.ai.ch/gerichte/gerichtsentscheide'
	reJahr=re.compile(r'(?:19|20)\d\d$')
	
	def request_generator(self):
		request1 = scrapy.Request(url=self.URL1, callback=self.parse_trefferliste, errback=self.errback_httpbin)
		request2 = scrapy.Request(url=self.URL2, callback=self.parse_trefferliste, errback=self.errback_httpbin)
		return [request1, request2]
	
	def __init__(self, neu=None):
		super().__init__()
		self.neu=neu
		self.request_gen = self.request_generator()


	def parse_trefferliste(self, response):
		logger.debug("parse_trefferliste response.status "+str(response.status))
		antwort=response.text
		logger.info("parse_trefferliste Rohergebnis "+str(len(antwort))+" Zeichen")
		logger.info("parse_trefferliste Rohergebnis: "+antwort[:30000])
	
		# Seit dem Umbau von www.ai.ch (November 2026) ist die Liste keine Tabelle mehr, sondern
		# <li class="file-listing-item"> mit einem Download-Link (/api/download?url=...) und dem
		# Titel in <span class="file-listing-item-title">.
		berichte=response.xpath("//li[contains(@class,'file-listing-item')]/a[@href]")
		
		logger.info("Gefunden: {} Dokumente".format(len(berichte)))
		if len(berichte)==0:
			# Eine leere Liste gibt es hier nicht: dann hat sich der Seitenaufbau geaendert.
			self.fehler+=1
			logger.error("Keine Dokumente auf "+response.url+" gefunden (Seitenaufbau geaendert?)")

		for entscheid in berichte:
			item={}
			logger.info("Verarbeite nun: "+entscheid.get())
			# Der Titel ist der erste Textknoten; dahinter steht ein Hinweis fuer Screenreader.
			titel=(entscheid.xpath("normalize-space(.//span[contains(@class,'file-listing-item-title')]/text()[1])").get() or '').strip()
			pdatum=self.reJahr.search(titel)
			if not pdatum:
				# Auf der Seite stehen auch Einzelentscheide ohne Jahr im Titel (Abschnitt
				# "Entscheide Geschaeftsbericht 2016"). Uebernommen werden nur die Jahresbaende.
				logger.info("Ueberspringe '{}': kein Jahresband (Titel endet nicht auf eine Jahreszahl).".format(titel))
				continue
			item['PDFUrls']=[response.urljoin(entscheid.xpath("./@href").get())]

			item['VGericht']=self.stufe2
			item['Num']=titel
			item['PDatum']=pdatum.group(0)
			item['Signatur'], item['Gericht'], item['Kammer']=self.detect("","",item['Num'])
			logger.info("Bislang gefunden: "+json.dumps(item))
			yield item
