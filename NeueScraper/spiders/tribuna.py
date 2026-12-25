# -*- coding: utf-8 -*-
import scrapy
import re
import logging
from urllib.parse import quote
from NeueScraper.spiders.basis import BasisSpider
from NeueScraper.pipelines import PipelineHelper as PH
import time

logger = logging.getLogger(__name__)

"""
Um einen Tribuna-Spider zu bauen, müssen die URLs und die Hostnamen angepasst werden.
Dazu dann in den Requests für Suche mit und ohne Datum die Trefferzahl auf 1 setzen (ist dort auf 20) und Seitennummer sowie im zweiten Request auch das Suche-ab-Datum markieren.
"""

class TribunaSpider(BasisSpider):
	MINIMUM_PAGE_LEN = 148
	MAX_PAGES = 20000
	reVor=re.compile('//OK\\[[0-9,\\.]+\\[')
	reAll=re.compile('(?<=,\\")[^\\"]*(?:\\\\\\"[^\\"]*)*(?=\\",)')
	reID=re.compile('[0-9a-f]{32}|[0-9]{15,17}')
	reDatum=re.compile('\d{4}-\d{2}-\d{2}')
	reRG=re.compile('[^0-9\\.:-]{3}.{3,}')
	reTreffer=re.compile('(?<=^//OK\\[)[0-9]+')
	reDecrypt=re.compile('(?<=//OK\[1,\[")[0-9a-f]+')
	reDecrypt2=re.compile('(?<=//OK)([0-9,"a-z.A-Z/\[\]]+partURL\",\")(?P<p1>[^"]+_)(?P<p2>[^"_]+)","(?P<p3>dossiernummer)","(?P<p4>[^"]+)')
	reDecode=re.compile(r'\\x([0-9A-Fa-f]{2})')

	rePfad=re.compile(r'[A-Z]:(?:\\.+)+\.pdf')
	rePfad2=re.compile(r'[0-9a-f]{128,192}|(?:[0-9a-zA-Z+/=]|\\x[0-9a-fA-F]{2}){100,200}')
	page_nr=0
	trefferzahl=0
	ENCRYPTED=False
	ASCII_ENCRYPTED=False
	COOKIE=False
	VKAMMER=True
	HOLE_AUCH_HTML = False

	# Tribuna-Versionen: Die Gerichte setzen unterschiedliche Staende ein. Sie unterscheiden sich
	# im Suchaufruf (LoadTableService.search): aeltere Staende erwarten 46 Parameter, neuere 47
	# (ein zusaetzlicher, leerer String nach den 20 Suchfeldern). Massgeblich bleibt die Vorlage
	# des jeweiligen Spiders. Lehnt der Server sie als unpassend ab, stellt der Lauf selbst auf
	# die andere Variante um (siehe gwt_ausnahme). tribuna_parameter: None = Vorlage unveraendert.
	tribuna_parameter = None
	tribuna_umgestellt = False
	GWT_STRING = 'java.lang.String/2004016611'
	GWT_LISTE = 'java.util.ArrayList/4159755760'
	
	#name = 'Tribuna, virtuell'
	
	def get_next_request(self):
		logger.info("Hole Treffer Nr. "+str(self.page_nr))
		millis=str(int(time.time()*1000))
		if self.ab is None:
			body = self.suchvorlage(self.RESULT_QUERY_TPL).format(page_nr=self.page_nr, millis=millis)
		else:
			body = self.suchvorlage(self.RESULT_QUERY_TPL_AB).format(page_nr=self.page_nr, millis=millis, datum=self.ab)
		self.page_nr=self.page_nr+1
		return body	
	
	def suchvorlage(self, vorlage):
		# Liefert die Vorlage des Spiders, ggf. auf die im Lauf erkannte Tribuna-Variante umgebaut.
		if self.tribuna_parameter is None:
			return vorlage
		variante = self.gwt_search_variante(vorlage, self.tribuna_parameter)
		if variante is None:
			logger.error("Suchvorlage laesst sich nicht auf "+str(self.tribuna_parameter)+" Parameter umbauen, verwende sie unveraendert.")
			return vorlage
		return variante

	@staticmethod
	def gwt_zerlege(vorlage):
		# Zerlegt eine GWT-RPC-Suchanfrage "7|0|<n>|<n Strings>|1|2|3|4|<k>|<k Typen>|<Werte>".
		# Liefert (kopf, strings, typen, werte) oder None, wenn es kein search-Aufruf in diesem Aufbau ist.
		# Platzhalter wie {page_nr} oder {datum} sind gewoehnliche Token und bleiben unberuehrt.
		t = vorlage.split('|')
		try:
			n = int(t[2])
			strings = t[3:3+n]
			rest = t[3+n:]
			if rest[:4] != ['1', '2', '3', '4'] or strings[3] != 'search':
				return None
			k = int(rest[4])
			return t[:2], strings, rest[5:5+k], rest[5+k:]
		except (ValueError, IndexError):
			return None

	@classmethod
	def gwt_search_variante(cls, vorlage, ziel):
		# Baut eine Suchanfrage auf 'ziel' Parameter um: 46 -> 47 haengt nach den String-Suchfeldern
		# (unmittelbar vor den drei int-Parametern) einen leeren String an, 47 -> 46 nimmt ihn wieder
		# heraus. Die Stringtabelle bleibt gleich. Liefert None, wenn der Umbau nicht sicher moeglich ist.
		z = cls.gwt_zerlege(vorlage)
		if z is None:
			return None
		kopf, strings, typen, werte = z
		if len(typen) == ziel:
			return vorlage
		try:
			i_string = str(strings.index(cls.GWT_STRING)+1)
			i_liste = str(strings.index(cls.GWT_LISTE)+1)
			i_int = str(strings.index('I')+1)
			i_leer = str(strings.index('')+1)
			erster_int = typen.index(i_int)
			# Position des ersten int-Werts: die Werte der Parameter davor ueberspringen.
			# Eine ArrayList steht als <Typ>|<Anzahl>|(<Elementtyp>|<Wert>)*, null als 0.
			c = 0
			for typ in typen[:erster_int]:
				if typ == i_liste and werte[c] != '0':
					if werte[c] != i_liste:
						return None
					c += 2+2*int(werte[c+1])
				else:
					c += 1
		except (ValueError, IndexError):
			return None
		typen = list(typen)
		werte = list(werte)
		if len(typen) == 46 and ziel == 47:
			typen.insert(erster_int, i_string)
			werte.insert(c, i_leer)
		elif len(typen) == 47 and ziel == 46:
			if typen[erster_int-1] != i_string or werte[c-1] != i_leer:
				return None
			del typen[erster_int-1]
			del werte[c-1]
		else:
			return None
		return '|'.join(kopf+[str(len(strings))]+strings+['1', '2', '3', '4', str(len(typen))]+typen+werte)

	def gwt_ausnahme(self, response):
		# Der Server hat statt //OK eine GWT-Ausnahme (//EX) geliefert. Frueher wurde das als
		# "0 Treffer" gewertet, der Lauf blieb ohne Fehlermeldung leer.
		text = response.text
		if 'IncompatibleRemoteServiceException' in text and not self.tribuna_umgestellt:
			z = self.gwt_zerlege(response.request.body.decode('utf-8'))
			jetzt = len(z[2]) if z else None
			andere = {46: 47, 47: 46}.get(jetzt)
			vorlage = self.RESULT_QUERY_TPL if self.ab is None else self.RESULT_QUERY_TPL_AB
			if andere and self.gwt_search_variante(vorlage, andere):
				self.tribuna_umgestellt = True
				self.tribuna_parameter = andere
				self.page_nr = self.page_nr-1
				body = self.get_next_request()
				logger.warning("Tribuna-Version: Der Server lehnt den Suchaufruf mit "+str(jetzt)+" Parametern ab. Wiederhole mit "+str(andere)+" Parametern. Die Vorlagen RESULT_QUERY_TPL und RESULT_QUERY_TPL_AB von "+type(self).__name__+" sollten auf "+str(andere)+" Parameter umgestellt werden.")
				yield response.request.replace(body=body, dont_filter=True)
				return
		# Nicht behebbar: als gescheiterten Request zaehlen (Scrapelog fehlerfrei=False, keine Loeschungen).
		self.fehler += 1
		logger.error("Tribuna-Server meldet eine Ausnahme statt eines Ergebnisses"+(" (auch nach Wechsel der Parameterzahl)" if self.tribuna_umgestellt else "")+": "+text[:1500])

	def request_generator(self):
		logger.info("request_generator: Self ist vom Typ: "+str(type(self)))			
		""" Generates scrapy frist request
		"""
		body=self.get_next_request()
		if self.COOKIE:
			orequest=scrapy.Request(url=self.RESULT_PAGE_URL, method="POST", body=body, headers=self.HEADERS, callback=self.parse_page, errback=self.errback_httpbin)
			request=scrapy.Request(url=self.COOKIE_INIT, headers=self.COOKIE_HEADERS, callback=self.set_cookie, errback=self.errback_httpbin, meta={'request': orequest, 'referrer_policy': "no-referrer"})
			return [request]
		else:
			request=scrapy.Request(url=self.RESULT_PAGE_URL, method="POST", body=body, headers=self.HEADERS, callback=self.parse_page, errback=self.errback_httpbin, meta={'referrer_policy': "no-referrer"})
		return [request]

	def __init__(self,ab=None, neu=None):
		self.neu=neu
		logger.info("__init__ in tribuna: Self ist vom Typ: "+str(type(self)))			
		super().__init__()
		self.ab = ab
		self.request_gen=self.request_generator()

	def set_cookie(self, response):	
		""" Parses the current search result page, downloads documents and yields the request for the next search
		result page
		"""
		logger.info("Response Cookie Init with "+self.COOKIE_INIT+" with status: "+str(response.status))
		if response.status == 200 and len(response.body) > self.MINIMUM_PAGE_LEN:
			# construct and download document links
			logger.info("Rohergebnis set_cookie: "+response.text)
			logger.info("Headers set_coookie: "+PH.mydumps(response.headers))
			cookie=response.headers['Set-Cookie'].decode('ascii').split(';')[0].encode('ascii')
			request=response.meta['request']
			request.headers['Cookie']=cookie
			logger.info("Starte nun Request "+request.url+" mit Header "+PH.mydumps(request.headers)+" und Body "+PH.mydumps(request.body))
			yield request

	def parse_page(self, response):	
		""" Parses the current search result page, downloads documents and yields the request for the next search
		result page
		"""
		logger.info("Anfrage war: "+response.request.body.decode('utf-8'))
		logger.info("Rohergebnis: "+response.text)
		if response.status == 200 and response.text.startswith('//EX'):
			for ergebnis in self.gwt_ausnahme(response):
				yield ergebnis
			return
		if response.status == 200 and len(response.body) > self.MINIMUM_PAGE_LEN:
			# construct and download document links

			if self.page_nr==1:
				treffer=self.reTreffer.search(response.text)
				if treffer:
					logger.info("Trefferzahl: "+treffer.group())
					self.trefferzahl=int(treffer.group())
			
			if self.trefferzahl>0:
				content = self.reVor.sub('',response.text)
			
				logger.info("Ergebnisseite: "+content)

				werte=self.reAll.findall(content)
				i=0
				for wert in werte:
					logger.info("Wert " +str(i)+": "+ wert)
					i=i+1

				korrektur=0
				brauchbar=True
			
				if self.reID.fullmatch(werte[3]):
					id_=werte[3]
				elif self.reID.fullmatch(werte[4]):
					id_=werte[4]
					korrektur=1
				elif self.reID.fullmatch(werte[5]):
					id_=werte[5]
					korrektur=2
				else:
					logger.error("Type mismatch keine ID '"+werte[3]+"', '"+werte[3+1]+"', '"+werte[3+2]+"'")	
					brauchbar=False

				vkammer=""
				if korrektur>0:
					if len(werte[3])>8:
						vkammer=werte[3]
					else:
						logger.warning("Type mismatch keine Kammer '"+werte[3]+"'")
			
				titel=werte[4+korrektur].replace("\\x27","'")
				if len(titel)<8:
					logger.warning("Type mismatch kein Titel '"+titel+"'")
					titel=""
				 
				if self.reNum.fullmatch(werte[5+korrektur]):
					num=werte[5+korrektur]
				elif self.reNum.fullmatch(werte[5+korrektur+1]):
					korrektur+=1
					num=werte[5+korrektur]
				elif self.reNum.fullmatch(werte[5+korrektur-1]):
					korrektur-=1
					num=werte[5+korrektur]
				else:
					logger.error("Type mismatch keine Geschäftsnummer '"+werte[5+korrektur-1]+"', '"+werte[5+korrektur]+"', '"+werte[5+korrektur+1]+"'")
					brauchbar=False

				if self.reDatum.fullmatch(werte[6+korrektur]):
					entscheiddatum=werte[6+korrektur]
				elif self.reDatum.fullmatch(werte[6+korrektur+1]):
					korrektur+=1
					entscheiddatum=werte[6+korrektur]
				else:
					logger.error("Type mismatch kein Entscheiddatum '"+werte[6+korrektur]+"', '"+werte[6+korrektur+1]+"'")
					brauchbar=False
			
				leitsatz=werte[7+korrektur].replace("\\x27","'")
				if len(leitsatz)<11:
					if leitsatz != '-':
						logger.warning("Type mismatch kein Leitsatz '"+leitsatz+"'")
					leitsatz=""

				neuePfadsyntax=False
				if self.rePfad.fullmatch(werte[8+korrektur]):
					pfad=werte[8+korrektur]
				elif self.rePfad.fullmatch(werte[8+korrektur+1]):
					korrektur+=1
					pfad=werte[8+korrektur]
				elif self.rePfad.fullmatch(werte[8+korrektur+2]):
					korrektur+=2
					pfad=werte[8+korrektur]
				elif self.rePfad.fullmatch(werte[8+korrektur+3]):
					korrektur+=3
					pfad=werte[8+korrektur]
				elif self.rePfad2.fullmatch(werte[8+korrektur]):
					pfad=werte[8+korrektur]
					neuePfadsyntax=True
				elif self.rePfad2.fullmatch(werte[8+korrektur+1]):
					korrektur+=1
					pfad=werte[8+korrektur]
					neuePfadsyntax=True
				elif self.rePfad2.fullmatch(werte[8+korrektur+2]):
					korrektur+=2
					pfad=werte[8+korrektur]
					neuePfadsyntax=True
				elif self.rePfad2.fullmatch(werte[8+korrektur+3]):
					korrektur+=3
					pfad=werte[8+korrektur]
					neuePfadsyntax=True
				else:
					logger.error("Type mismatch kein Pfad '"+werte[8+korrektur]+"', '"+werte[8+korrektur+1]+"', '"+werte[8+korrektur+2]+"'")	
					brauchbar=False

				l=len(werte)
				if neuePfadsyntax==True and l>22:
					l=l-8
				if self.reDatum.fullmatch(werte[l-1]):
					publikationsdatum=werte[l-1]
				elif self.reDatum.fullmatch(werte[l-2]):
					publikationsdatum=werte[l-2]
				else:
					logger.warning("Type mismatch letzter und vorletzter Eintrag kein Publikationsdatum '"+werte[len(werte)-1]+"', '"+werte[len(werte)-2]+"'")
					publikationsdatum=""


				if len(werte)>10+korrektur and self.reRG.fullmatch(werte[9+korrektur]):
					rechtsgebiet=werte[9+korrektur]
				elif len(werte)>11+korrektur and self.reRG.fullmatch(werte[10+korrektur]):
					rechtsgebiet=werte[10+korrektur]
				else:
					rechtsgebiet=""
					if len(werte)>10+korrektur:
						logger.warning("Type mismatch kein Rechtsgebiet '"+werte[9+korrektur]+"', '"+werte[10+korrektur]+"'")
					else:
						logger.warning("Type mismatch kein Rechtsgebiet '"+werte[9+korrektur]+"'")

				if brauchbar:
					numstr = num.replace(" ", "_")
					#Ist die Signatur nicht eindeutig, so muss hier differenziert werden
					signatur, gericht, kammer=self.detect("",vkammer,num)
				
					vgericht=gericht
					if not vkammer:
						vkammer=kammer
					
					item = {
						'Kanton': self.kanton_kurz,
						'Num':num ,
						'Kammer':kammer,
						'EDatum': entscheiddatum,
						'PDatum': publikationsdatum,
						'Titel': titel,
						'Leitsatz': leitsatz,
						'Rechtsgebiet': rechtsgebiet,
						'DocId':id_,
						'Raw': content,
						'Signatur': signatur, 
						'Gericht': gericht,
						'VGericht': vgericht,
						'VKammer': vkammer
					}				
				
					logger.info("Pfad: "+pfad)
					
					html_request=None
					if self.HOLE_AUCH_HTML:
						body=self.HTML_REQUEST.format(id_)
						html_request=scrapy.Request(url=self.RESULT_PAGE_URL, method="POST", body=body, headers=self.HEADERS, callback=self.hole_html, errback=self.errback_httpbin, meta={"item":item})
								
					if self.ENCRYPTED:
						if neuePfadsyntax:
							if "\\x" in pfad:
								pfad = self.reDecode.sub(lambda m: chr(int(m.group(1), 16)), pfad)
							pfad=numstr+"_"+pfad+"|dossiernummer|"+numstr
						elif self.ASCII_ENCRYPTED:
							ascii_pfad=''
							for c in pfad:
								ascii_pfad += '|'+str(ord(c))
							pfad=ascii_pfad.replace("|92|92","|92")
						body=self.DECRYPT_START+pfad+self.DECRYPT_END
						logger.info("Decrypt-Body: "+body)
						yield scrapy.Request(url=self.DECRYPT_PAGE_URL, method="POST", body=body, headers=self.HEADERS, callback=self.decrypt_path, errback=self.errback_httpbin, meta={"item":item, "html_request":html_request})
					else:
						href = self.PDF_PATTERN.format(self.DOWNLOAD_URL, numstr, id_,self.PDF_PATH, id_, numstr)
						item['PDFUrls']=[href]
						if html_request:
							yield html_request
						else:
							yield item
				else:
					logger.error("Parse Fehler bei Treffer "+str(self.page_nr)+" String: "+content)
			else:
				logger.warning("0 Treffer")
			if self.page_nr < min(self.trefferzahl, self.MAX_PAGES):
				body = self.get_next_request()
				yield scrapy.Request(url=self.RESULT_PAGE_URL, method="POST", body=body, headers=self.HEADERS, callback=self.parse_page, errback=self.errback_httpbin)
		else:
			logger.error("ungültige Antwort")

	def decrypt_path(self, response):
		logger.info("Decrypt-Request: "+response.request.url)
		item=response.meta['item']
		html_request=response.meta['html_request']
		logger.info("Decrypt-Path für DocID "+item['DocId'])
		if response.status == 200:
			logger.info("Rohergebnis Decrypt: "+response.text)
			code=self.reDecrypt.search(response.text)
			if code:
				numstr = item['Num'].replace(" ", "_")
				href=self.PDF_PATTERN.format(self.DOWNLOAD_URL,numstr,item['DocId'],code.group(),numstr)
				logger.info("PDF-URL: "+href)
				item['PDFUrls']=[href]
				if html_request:
					yield html_request
				else:
					yield item
			else:
				code=self.reDecrypt2.search(response.text)
				if code:
					p2 = self.reDecode.sub(lambda m: chr(int(m.group(1), 16)), code.group("p2"))
					href=self.PDF_PATTERN.format(self.DOWNLOAD_URL,code.group("p1")+p2,quote(p2),code.group("p4"))
					logger.info("V2 PDF-URL: "+href)
					item['PDFUrls']=[href]
					if html_request:
						yield html_request
					else:
						yield item
					
				else:
					logger.error("Gecrypteter Pfad konnte nicht geparst werden.")
					if html_request:
						yield html_request
					
		else:
			logger.error("Keine Antwort für gecrypteten Pfad")
			if html_request:
				yield html_request
			
	# GWT-RPC-Antwort: //OK[<Zahlen>,["String1","String2",...],<Flags>,<Version>]
	# Die Strings sind JavaScript-Literale: Escapes (\xHH, \uHHHH, \", \\, \n ...) und
	# Strings ueber ca. 64 KB werden in Stuecken geliefert und mit + verkettet ("a"+"b").
	reGWTString = re.compile(r'"((?:[^"\\]|\\.)*)"', re.S)
	reJSEscape = re.compile(r'\\(x[0-9A-Fa-f]{2}|u[0-9A-Fa-f]{4}|.)', re.S)
	JS_ESCAPES = {'n': '\n', 't': '\t', 'r': '\r', 'b': '\b', 'f': '\f', 'v': '\v', '0': '\0'}

	@classmethod
	def js_unescape(cls, s):
		def ersetze(m):
			g = m.group(1)
			if g[0] in 'xu' and len(g) > 1:
				return chr(int(g[1:], 16))
			return cls.JS_ESCAPES.get(g, g)
		return cls.reJSEscape.sub(ersetze, s)

	@classmethod
	def gwt_stringtabelle(cls, antwort):
		# Liefert die Stringtabelle einer GWT-RPC-Antwort als Liste dekodierter Strings.
		# Vor der Tabelle stehen nur Zahlen, daher beginnt sie beim ersten '["'.
		pos = antwort.index('["') + 1
		werte = []
		verkettet = False
		while True:
			match = cls.reGWTString.match(antwort, pos)
			if not match:
				break
			wert = cls.js_unescape(match.group(1))
			if verkettet:
				werte[-1] += wert
			else:
				werte.append(wert)
			pos = match.end()
			if antwort.startswith('+', pos):
				verkettet = True
			elif antwort.startswith(',', pos):
				verkettet = False
			else:
				break
			pos += 1
		return werte

	def hole_html(self, response):
		logger.info("HTML-Request: "+response.request.url)
		item=response.meta['item']
		logger.info("HTMLseite: "+response.text)
		# Das Item wird in jedem Fall weitergegeben (notfalls nur mit PDF), damit ein
		# Fehler beim HTML nicht den ganzen Entscheid kostet.
		try:
			werte=self.gwt_stringtabelle(response.text)
			if "xhtml" in werte:
				html_string=werte[werte.index("xhtml")+1]
				logger.info("html: "+str(len(html_string))+" Zeichen für "+item.get('Num', ''))
				item['HTMLUrls']=[response.request.url]
				PH.write_html(html_string, item, self)
			else:
				logger.warning("Kein HTML (xhtml) in der Antwort für "+item.get('Num', ''))
		except Exception as e:
			item.pop('HTMLUrls', None)
			item.pop('HTMLFiles', None)
			logger.error("HTML für "+item.get('Num', '')+" nicht lesbar ("+repr(e)+"), Entscheid wird nur mit PDF übernommen.")
		yield item
			


