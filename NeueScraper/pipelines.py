# -*- coding: utf-8 -*-

# Define your item pipelines here
#
# Don't forget to add your pipeline to the ITEM_PIPELINES setting
# See: https://docs.scrapy.org/en/latest/topics/item-pipeline.html

import os
import logging
import re
import sys
import traceback
import hashlib
import json
import scrapy
import inspect
from scrapy.utils.python import to_bytes
# from scrapy.utils.boto import is_botocore
from twisted.internet import defer, threads
from itemadapter import ItemAdapter
from scrapy.exceptions import DropItem
from io import BytesIO
from lxml import etree
import datetime
import operator
import pysftp
import posixpath
import pathlib
import time
from scrapy.settings import Settings
from scrapy.exceptions import IgnoreRequest, NotConfigured
import requests
import hashlib
import base64, binascii



filenamechars=re.compile("[^-a-zA-Z0-9]")
filenameparts=re.compile(r'/(?P<stamm>(?P<signatur>[^_]+_[^_]+_[^_]+)[^\.]+)\.(?P<endung>\w+)')
logger = logging.getLogger(__name__)
# pdfminer protokolliert auf DEBUG jeden gelesenen Token (mehrere tausend Zeilen pro PDF-Seite).
# Scrapy laeuft standardmaessig auf DEBUG, daher hier auf WARNING begrenzen.
logging.getLogger('pdfminer').setLevel(logging.WARNING)

from urllib.parse import urlparse

from scrapy.pipelines.files import FilesPipeline
from scrapy.pipelines.files import FileException
from scrapy.pipelines.files import S3FilesStore
from scrapy.pipelines.files import FSFilesStore
from scrapy.pipelines.files import GCSFilesStore
from scrapy.pipelines.files import FTPFilesStore

class MyWriterPipeline:
	def open_spider(self,spider):
		logger.debug("pipeline open")
		# Scrapelog erst im spider_closed-Signal schreiben: dort kommt 'reason' mit.
		# Im item-pipeline close_spider ist die finish_reason-Statistik noch NICHT
		# gesetzt (laeuft vor dem Signal).
		spider.crawler.signals.connect(self.on_spider_closed, signal=scrapy.signals.spider_closed)

	def on_spider_closed(self, spider, reason):
		logger.debug('pipeline spider_closed')
		# Scrapelog-Modell: der Scraper schreibt nur, WAS er gelesen hat. Diff,
		# Tombstones, Index/Jobs/Sitemap macht der Konsolidierer.
		# Ein NICHT sauber beendeter Lauf wird NICHT verworfen: erfolgreich gescrapte
		# Entscheide sollen uebernommen werden, er darf aber KEINE Loeschungen
		# ausloesen. Dazu traegt das Scrapelog das Flag 'vollstaendig' -- nur bei
		# vollstaendigem Lauf darf der Konsolidierer in-Scope nicht gesehene
		# Dokumente als entfernt werten (Tombstones).
		# 'reason' ist der autoritative finish_reason (siehe open_spider).
		finish_reason = reason
		vollstaendig = (finish_reason == 'finished')
		fehler_dokumente = getattr(spider, 'fehler', 0)
		fehlerfrei = (fehler_dokumente == 0)
		if not fehlerfrei:
			logger.warning(
				f'Spider {spider.name}: {fehler_dokumente} Request(s) dauerhaft gescheitert '
				f'-> Scrapelog fehlerfrei=False (Konsolidierer: keine Loeschungen).'
			)
		if not vollstaendig:
			logger.warning(
				f'Spider {spider.name}: finish_reason={finish_reason!r} != finished -> '
				f'Scrapelog als TEILWEISE markiert (nur Upserts, keine Loeschungen).'
			)

		start_dt = None
		try:
			start_dt = spider.crawler.stats.get_value('start_time')
		except Exception:
			pass
		now = datetime.datetime.utcnow()
		basis_dt = start_dt if start_dt else now
		run_start = basis_dt.strftime('%Y-%m-%dT%H:%M:%SZ')
		run_start_fs = basis_dt.strftime('%Y-%m-%dT%H-%M-%SZ')
		run_end = now.strftime('%Y-%m-%dT%H:%M:%SZ')

		if getattr(spider, 'neu', None) == 'neu':
			scope = {'typ': 'voll', 'neuaufbau': True}
		elif getattr(spider, 'ab', None) or getattr(spider, 'bis', None):
			scope = {'typ': 'bereich', 'ab': getattr(spider, 'ab', None), 'bis': getattr(spider, 'bis', None)}
		else:
			scope = {'typ': 'voll'}

		# Gescrapte Dokumente aus files_written gruppieren (docid = Pfad ohne Endung).
		# Pro Datei die EIGENE Checksum (die .json-Checksum ist der Inhalts-Hash vor
		# dem Einfuegen des Checksum-Feldes -> konsistent fuer Aenderungserkennung,
		# aber kein Byte-Hash der fertigen Datei).
		gruppen = {}
		for pfad, meta in spider.files_written.items():
			if isinstance(meta, dict) and meta.get('status') == 'nicht_mehr_da':
				continue
			base, _punkt, _endung = pfad.rpartition('.')
			if not base:
				continue
			gruppen.setdefault(base, {})[pfad] = meta
		scraped = {}
		for docid, files in gruppen.items():
			# Pro Datei Checksum UND Status (neu/geaendert/identisch), den checkfile
			# aus alt_scrape ermittelt hat. Der Konsolidierer macht daraus die vollen
			# Zustaende (nicht_mehr_da, *_wieder_da) anhand der Baseline.
			dateien = {
				fn: ({'checksum': m.get('checksum'), 'status': m.get('status')}
				     if isinstance(m, dict) else {'checksum': None, 'status': None})
				for fn, m in files.items()
			}
			quelle = next((m for fn, m in files.items() if fn.endswith('.json') and isinstance(m, dict)), None)
			if quelle is None:
				quelle = next((m for m in files.values() if isinstance(m, dict)), {})
			sd = quelle.get('scrapedate')
			st = quelle.get('scrapetime')
			scrapedate = (sd + 'T' + st + 'Z') if (sd and st) else sd
			scraped[docid] = {'scrapedate': scrapedate, 'dateien': dateien}

		report = {
			'spider': spider.name,
			'vollstaendig': vollstaendig,
			'finish_reason': finish_reason,
			'fehlerfrei': fehlerfrei,
			'fehler_dokumente': fehler_dokumente,
			'job': getattr(spider, 'scrapy_job', None),
			'scope': scope,
			'run_start': run_start,
			'run_end': run_end,
			'scraped': scraped,
		}
		if getattr(spider, 'datumskorrekturen', None):
			# Unplausible Entscheiddaten (siehe PipelineHelper.pruefe_edatum)
			report['datumskorrekturen'] = spider.datumskorrekturen
		job_fs = (getattr(spider, 'scrapy_job', None) or 'nojob').replace('/', '-')
		pfad_scrapelog = 'Scrapelog/' + spider.name + '/Report_' + run_start_fs + '_' + job_fs + '.json'
		MyFilesPipeline.common_store.persist_file(
			pfad_scrapelog, BytesIO(json.dumps(report).encode(encoding='UTF-8')),
			info=None, ContentType='application/json', LogFlag=False
		)
		logger.info(
			f'Scrapelog geschrieben: {pfad_scrapelog} '
			f'({len(scraped)} Dokumente, scope={scope})'
		)

	def process_item(self, item, spider):
		logger.debug("pipeline item")
		logFlag=True

		if 'Entscheidquellen' in item:
			upload_file_key="Entscheidquellen.csv"
			upload_file_content=item['Entscheidquellen']
			contentType="text/csv"
			logFlag=False
		elif 'Spiderliste' in item:
			upload_file_key="Spiderliste.xml"
			upload_file_content=item['Spiderliste']
			contentType='text/xml'
			logFlag=False
		elif 'Facetten' in item:
			upload_file_key="Facetten_alle.json"
			upload_file_content=item['Facetten']
			contentType='application/json'
			logFlag=False
		elif 'htaccess' in item:
			upload_file_key=".htaccess"
			upload_file_content=item['htaccess']
			contentType='text/plain'
			logFlag=False

		else:
			pfad=PipelineHelper.file_path(item, spider)
			if 'Num' in item:
				logger.info("Geschäftsnummer: "+item['Num'])
			else:
				logger.warning("keine Geschäftsnummer!")
				item['Num']='unknown'
				item['noNumDisplay']=True
			pdf_da = ('PDFFiles' in item and item['PDFFiles'])
			zweitnum=[]
			if pdf_da: # Schauen ob das PDF wirklich da ist
				if not (item['PDFFiles'][0]['path'] in spider.files_written):
					logger.error(item['PDFFiles'][0]['path']+" wurde nicht geschrieben.")
					pdf_da=False
				else:
					pdfpfad=item['PDFFiles'][0]['path'][:-4]
					if not(pdfpfad==pfad):
						logger.error("Pdf-file hat Pfad "+pdfpfad+" statt "+pfad+" und gehört bereits zu einem anderen Dokument.")
						if pdfpfad in spider.numliste:
							zweitnum=spider.numliste[pdfpfad]
							pfad=pdfpfad
						else:
							logger.error("Dokument "+pdfpfad+" noch nicht eingetragen, joinen daher nicht möglich.")
							raise DropItem(f"PDF hat Pfad {pdfpfad} statt {pfad} und Dateien können nicht zusammengeführt werden für {item['Num']}")
			if not(pdf_da) and not('HTMLFiles' in item and item['HTMLFiles']):
				logger.error("weder PDF noch HTML geholt ("+item['Num']+")")
				# Bei doppelten Dateien muss ich alle entfernen
				json_file_key=pfad+".json"
				if json_file_key in spider.files_written and not 'quelle' in spider.files_written[json_file_key]:
					if (pfad+".pdf" in spider.files_written and not 'quelle' in spider.files_written[pfad+".pdf"]) or (pfad+".html" in spider.files_written and not 'quelle' in spider.files_written[pfad+".html"]):
						logger.warning("zu einem defekten oder nicht vorhandenem pdf gibt es bereits ein .json mit korrektem .pdf oder .html. Daher bleib das json "+json_file_key)
					else:
						logger.warning("bereits geschriebenes json wegen fehlendem/kaputten PDF/HTML entfernt: "+item['Num']+", "+json_file_key+")")
						del spider.files_written[json_file_key];
				else:
					logger.warning("noch nicht bereits geschriebenes json bei fehlendem/kaputten PDF/HTML entfernt: "+item['Num']+", "+json_file_key+")")
					
				
				# Sollen wir Urteile ohne Text auch nehmen?
				raise DropItem(f"Missing File for {item['Num']}")
			else:
				#upload_file_content=PipelineHelper.make_xml(item,spider)
				#vorher noch das json Schreiben
				json_content, json_checksum = PipelineHelper.make_json(item,spider,pfad,zweitnum)
				json_contentType="application/json"
				json_file_key=pfad+".json"
				#MyS3FilesStore.shared_store.persist_file(json_file_key, BytesIO(json_content.encode(encoding='UTF-8')), info=None, spider=spider, meta=None, headers=None, item=item, ContentType=json_contentType, LogFlag=logFlag, checksum=json_checksum)
				MyFilesPipeline.common_store.persist_file(json_file_key, BytesIO(json_content.encode(encoding='UTF-8')), info=None, spider=spider, meta=None, headers=None, item=item, ContentType=json_contentType, LogFlag=logFlag, checksum=json_checksum)
			
				#contentType="text/xml"
				#upload_file_key=PipelineHelper.file_path(item, spider)+".xml"
				upload_file_key=None

		#MyS3FilesStore.shared_store.persist_file(upload_file_key, BytesIO(upload_file_content.encode(encoding='UTF-8')), info=None, spider=spider, meta=None, headers=None, item=item, ContentType=contentType, LogFlag=logFlag)
		if upload_file_key:
			MyFilesPipeline.common_store.persist_file(upload_file_key, BytesIO(upload_file_content.encode(encoding='UTF-8')), info=None, spider=spider, meta=None, headers=None, item=item, ContentType=contentType, LogFlag=logFlag)

		return item



class SFTPFilesStore:
	SFTP_USERNAME = None
	SFTP_PASSWORD = None
	BASEDIR='/home/entsche1/public_html/entscheide/docs'
	instanz = None
	sftp_instanz = None
	sftp_instanz_dir = None
	sftp_usage_count = 0
	# Externe IP-Adresse (für Logmeldungen) - wird nur einmal pro Spider-Lauf
	# ermittelt, damit nicht jeder SFTP-Aufruf einen synchronen HTTP-Request
	# an api.ipify.org auslöst und dort potenziell hängenbleibt.
	_cached_ip = None
	# Schwelle für Connection-Recycling: nach so vielen putfo-Aufrufen wird die
	# bestehende SFTP-Connection geschlossen und eine frische geöffnet.
	SFTP_RECYCLE_AFTER = 1000

	def __init__(self, uri=None):
		if uri is None:
			logger.debug("__init__ ohne uri aufgerufen")
			settings = Settings()
			if settings:
				uri=settings['FILES_STORE']
			else:
				logger.error("keine uri gesetzt und auch kein settings bekommen")
			uri='sftps://entscheidsuche.ch'
		else:
			logger.debug("__init__ mit uri '"+uri+"' aufgerufen")

		if not uri.startswith("sftp://"):
			logger.error(f"Incorrect URI scheme in {uri}, expected 'sftp'")
			raise ValueError(f"Incorrect URI scheme in {uri}, expected 'sftp'")
		SFTPFilesStore.instanz=self
		logger.info("SFTP Instanz gesetzt.")
		u = urlparse(uri)
		self.host = u.hostname
		self.username = u.username or self.SFTP_USERNAME
		self.password = u.password or self.SFTP_PASSWORD
		self.basedir = self.BASEDIR
		logger.info(f"init sftp: Username ({self.username}), Passwort({('*'*len(self.password))}) und Basedir({self.basedir}) gesetzt")

	def persist_file(self, path, buf, info=None, meta=None, headers=None, item=None, spider=None, ContentType=None, LogFlag=True, checksum=None):
		logger.info(f"SFTP-persist_file Pfad: {path}")
		if (not spider) and info:
			spider=info.spider

		# Upload file to SFTP
		existiert_bereits, neubuf=PipelineHelper.checkfile(spider, path, buf, checksum,LogFlag)
		if not existiert_bereits:
			fullpath = f'{self.basedir}/{path}'
			SFTPFilesStore.sftp_store_file(path=fullpath, file=neubuf, host=self.host, username=self.username, password=self.password)

	def stat_file(self, path, info):
		return {}


	@staticmethod
	def sftp_makedirs_cwd(sftp, path, first_call=True):
		"""Set the current directory of the FTP connection given in the ``ftp``
		argument (as a ftplib.FTP object), creating all parent directories if they
		don't exist. The ftplib.FTP object must be already connected and logged in.
		"""
		
		logger.info(f"sftp_makedirs: Path {path}, first_call {first_call}")
		try:
			sftp.chdir(path)
		except:
			SFTPFilesStore.sftp_makedirs_cwd(sftp, posixpath.dirname(path), False)
			logger.info(f"mkdir {path}")
			sftp.mkdir(path)
			if first_call:
				sftp.chdir(path)

	@classmethod
	def _get_ip(cls):
		"""Ermittelt die externe IP einmal pro Lauf und cached sie.
		Verhindert, dass jeder sftp_store_file-Aufruf einen synchronen
		HTTP-Request macht, der den Reactor blockieren kann."""
		if cls._cached_ip is None:
			try:
				cls._cached_ip = requests.get('https://api.ipify.org', timeout=2).text
			except Exception as e:
				logger.warning(f"_get_ip: api.ipify.org nicht erreichbar ({e!r}), nutze 'unknown'.")
				cls._cached_ip = 'unknown'
		return cls._cached_ip

	@staticmethod
	def sftp_store_file(*, path, file, host, username, password):
		"""Opens a SFTP connection with passed credentials, sets current directory
		to the directory extracted from given path, then uploads the file to server.
		Loggt Entry/Exit/Duration auf INFO, damit Hänger im SFTP-Pfad sofort sichtbar sind.
		Re-cycelt die SFTP-Verbindung alle SFTP_RECYCLE_AFTER putfo-Aufrufe.
		"""
		# Grösse der Datei für die Log-Zeile bestimmen (best-effort)
		size = -1
		try:
			cur = file.tell()
			file.seek(0, 2)
			size = file.tell()
			file.seek(cur)
		except Exception:
			pass
		ip = SFTPFilesStore._get_ip()
		logger.info(f"SFTP entry path={path} size={size}")
		t_start = time.monotonic()

		cnopts = pysftp.CnOpts()
		# Eigentlich sollte hier auf ein Hostsfile zugegriffen werden, aber das geht nicht so einfach.
		cnopts.hostkeys = None
		try:
			sftp = None
			file.seek(0)
			dirname, filename = posixpath.split(path)

			if SFTPFilesStore.sftp_instanz and SFTPFilesStore.sftp_instanz_dir == dirname:
				if SFTPFilesStore.sftp_usage_count > SFTPFilesStore.SFTP_RECYCLE_AFTER:
					# bestehende Verbindung schliessen und frische öffnen
					try:
						SFTPFilesStore.sftp_instanz.close()
					except Exception as e:
						logger.warning(f"SFTP-Recycling: close() fehlgeschlagen: {e!r}")
					logger.info(f"SFTP-Recycling: Verbindung nach {SFTPFilesStore.sftp_usage_count} Uses erneuert.")
					SFTPFilesStore.sftp_instanz = None
					SFTPFilesStore.sftp_instanz_dir = None
					SFTPFilesStore.sftp_usage_count = 0
				sftp = SFTPFilesStore.sftp_instanz
				if sftp is not None:
					try:
						logger.debug(f"Schreibe nun in bereits geöfnnete sftp-Verbindung in Pfad {path} die Datei {filename}")
						sftp.putfo(file, filename, confirm=False)
						file.close()
						SFTPFilesStore.sftp_usage_count += 1
						logger.debug(f"Erfolg bei sftp-Verbindung in Pfad {path} die Datei {filename} mit IP {ip}")
					except Exception as e:
						logger.error(f"Inner SFTP Exception mit bestehender Verbindung {e.__class__.__name__}: {e!r} mit IP {ip}.")
						logger.info("versuche es erneut mit neuer Verbindung")
						file.seek(0)
						sftp = None
						SFTPFilesStore.sftp_instanz = None
						SFTPFilesStore.sftp_instanz_dir = None
						SFTPFilesStore.sftp_usage_count = 0
			if sftp is None:
				sftp = pysftp.Connection(host=host, username=username, password=password, cnopts=cnopts, log=True)
				if sftp:
					try:
						SFTPFilesStore.sftp_makedirs_cwd(sftp, dirname)
						logger.info(f"Schreibe in neue Verbindung für Pfad {path} die Datei {filename}")
						sftp.putfo(file, filename, confirm=False)
						file.close()
						SFTPFilesStore.sftp_instanz = sftp
						SFTPFilesStore.sftp_instanz_dir = dirname
						SFTPFilesStore.sftp_usage_count = 1  # gerade einmal verwendet
					except Exception as e:
						logger.error(f"Inner SFTP Exception mit neuer Verbindung {e.__class__.__name__}: {e!r} mit IP {ip}.")
				else:
					logger.error(f"Konnte keine sftp-Verbindung öffnen mit {ip}.")
		except Exception as e:
			logger.error(f"Outer SFTP Exception {e} occurred mit {ip}.")
		finally:
			dur = time.monotonic() - t_start
			logger.info(f"SFTP exit path={path} duration={dur:.2f}s")




class MyS3FilesStore(S3FilesStore):
	AWS_ENDPOINT_URL = "s3://entscheidsuche.ch"
	AWS_REGION_NAME = "eu-west-3"
	AWS_USE_SSL = None
	AWS_VERIFY = None
	shared_s3_bucket = None
	shared_s3_prefix = None
	instanz = None

	POLICY = 'private'  # Overriden from settings.FILES_STORE_S3_ACL in FilesPipeline.from_settings
	HEADERS = {
		'Cache-Control': 'max-age=172800',
	}

	def __init__(self,uri=None):
		if uri is None:
			logger.debug("__init__ ohne uri aufgerufen")
			settings = Settings()
			if settings:
				uri=settings['FILES_STORE']
			else:
				logger.error("keine Store_uri gesetzt und auch kein settings bekommen")
		else:
			logger.debug("__init__ mit uri '"+uri+"' aufgerufen")

		self.is_botocore = is_botocore()
		if self.is_botocore:
			import botocore.session
			session = botocore.session.get_session()
			self.s3_client = session.create_client(
				's3',
				aws_access_key_id=self.AWS_ACCESS_KEY_ID,
				aws_secret_access_key=self.AWS_SECRET_ACCESS_KEY,
				endpoint_url=self.AWS_ENDPOINT_URL,
				region_name=self.AWS_REGION_NAME,
				use_ssl=self.AWS_USE_SSL,
				verify=self.AWS_VERIFY
			)
			MyS3FilesStore.shared_s3_client=self.s3_client #Damit auch die anderen Schreiboperationen diesen Client mit nutzen können
		else:
			from boto.s3.connection import S3Connection
			self.S3Connection = S3Connection(self.AWS_ACCESS_KEY_ID, self.AWS_SECRET_ACCESS_KEY)
		if not uri.startswith("s3://"):
			raise ValueError(f"Incorrect URI scheme in {uri}, expected 's3'")
		self.bucket, self.prefix = uri[5:].split('/', 1)
		MyS3FilesStore.shared_s3_bucket=self.bucket
		MyS3FilesStore.shared_s3_prefix=self.prefix
		logger.info("_common_store_ in MyS3FilesStore gesetzt")
		MyS3FilesStore.insanz=self
		logger.info("SFTP Instanz gesetzt.")

	def stat_file(self, path, info):
		def _onsuccess(boto_key):
			if self.is_botocore:
				checksum = boto_key['ETag'].strip('"')
				last_modified = boto_key['LastModified']
				modified_stamp = time.mktime(last_modified.timetuple())
			else:
				checksum = boto_key.etag.strip('"')
				last_modified = boto_key.last_modified
				modified_tuple = parsedate_tz(last_modified)
				modified_stamp = int(mktime_tz(modified_tuple))
			return {'checksum': checksum, 'last_modified': modified_stamp}
		return self._get_boto_key(path).addCallback(_onsuccess)

	def persist_file(self, path, buf, info=None, meta=None, headers=None, item=None, spider=None, ContentType=None, LogFlag=True, checksum=None):
		logger.info(f"S3-persist_file Pfad: {path}")
		if meta==None:
			meta={}

		if (not spider) and info:
			spider=info.spider
		# Keine Tags machen sondern Metadaten, da Tags teuer sind.
		if spider:
			PipelineHelper.get_meta(item, spider,meta)

		# Upload file to S3 storage
		key_name = f'{self.prefix}{path}'
		logger.debug("pf key_name: "+key_name)
		existiert_bereits, neubuf=PipelineHelper.checkfile(spider, path, buf, checksum,LogFlag)
		if not existiert_bereits:
			if self.is_botocore:
				logger.debug("pf is_botocore")
				extra = self._headers_to_botocore_kwargs(self.HEADERS)
				if headers:
					extra.update(self._headers_to_botocore_kwargs(headers))
				logger.debug("pf schreibe nun")
				return threads.deferToThread(
					self.s3_client.put_object,
					Bucket=self.bucket,
					Key=key_name,
					Body=neubuf,
					Metadata={k: str(v) for k, v in (meta or {}).items()},
					ACL=self.POLICY,
					ContentType=ContentType,
					**extra)
			else: #ohne botocore noch keine Metadaten und Tags
				logger.debug("pf not is_botocore")
				b = self._get_boto_bucket()
				k = b.new_key(key_name)
				if meta:
					for metakey, metavalue in meta.items():
						k.set_metadata(metakey, str(metavalue))
				h = self.HEADERS.copy()
				if headers:
					h.update(headers)
				return threads.deferToThread(
					k.set_contents_from_string, neubuf.getvalue(),
					headers=h, policy=self.POLICY)

	def _get_boto_bucket(self):
		logger.debug("AWS_ACCESS_KEY_ID: "+self.AWS_ACCESS_KEY_ID+"AWS_SECRET_ACCESS_KEY"+self.AWS_SECRET_ACCESS_KEY)
		# disable ssl (is_secure=False) because of this python bug:
		# https://bugs.python.org/issue5103
		c = self.S3Connection(self.AWS_ACCESS_KEY_ID, self.AWS_SECRET_ACCESS_KEY, is_secure=False)
		return c.get_bucket(self.bucket, validate=False)

	def _get_boto_key(self, path):
		key_name = f'{self.prefix}{path}'
		logger.debug("gbk key_name: "+key_name)
		if self.is_botocore:
			logger.debug("gbk is_botocore")
			return threads.deferToThread(
				self.s3_client.head_object,
				Bucket=self.bucket,
				Key=key_name)
		else:
			logger.debug("gkb not is_botocore")
			b = self._get_boto_bucket()
			return threads.deferToThread(b.get_key, key_name)


class NeuescraperPipeline:
	def process_item(self, item, spider):
		return item

class PipelineHelper:

	# Plausibilitaetspruefung Entscheiddatum (EDatum)
	# Quellen liefern gelegentlich Tippfehler im Jahr (z.B. SZ_Verwaltungsgericht
	# "0206-04-21" fuer 2026-04-21). Ein solches Datum landet sonst in Dokument-ID,
	# Anzeige und Zeitachse. Gilt das Jahr als unplausibel (vor DATUM_MIN_JAHR oder
	# nach dem laufenden Jahr), wird versucht, es eindeutig zu reparieren:
	#   Fenster = [juengstes Jahr in der Geschaeftsnummer, PDatum-Jahr bzw. laufendes Jahr]
	#   Kandidaten = Jahr mit einer eingefuegten/entfernten/ersetzten Ziffer oder zwei
	#   vertauschten Ziffern. Genau ein Kandidat im Fenster -> uebernehmen.
	# Sonst wird EDatum verworfen; file_path/make_json fallen dann auf PDatum zurueck.
	# Beides wird als ERROR geloggt, fuehrt aber nicht zum Abbruch und setzt
	# spider.fehler bewusst NICHT: das wuerde den Lauf als nicht fehlerfrei markieren
	# und damit alle Loeschungen (auch die der alten, fehlerhaften ID) blockieren.
	# Die Korrekturen stehen zusaetzlich in den Scrapy-Stats und im Scrapelog.
	DATUM_MIN_JAHR = 1800
	reDatumPruefbar = re.compile(r'^(?P<Jahr>\d{1,5})(?P<Rest>-\d\d-\d\d)?$')
	reJahrInNum = re.compile(r'(?<!\d)(?:18|19|20)\d\d(?!\d)')

	@staticmethod
	def jahr_plausibel(datum, akt_jahr):
		# None = nicht pruefbar (anderes Format) -> wird nicht angetastet.
		if not datum or datum == "nodate":
			return None
		match = PipelineHelper.reDatumPruefbar.match(datum)
		if not match:
			return None
		return PipelineHelper.DATUM_MIN_JAHR <= int(match.group('Jahr')) <= akt_jahr

	@staticmethod
	def jahr_varianten(jahr):
		# Alle Jahreszahlen, die sich durch genau einen Tippfehler von 'jahr' unterscheiden.
		varianten = set()
		for s in {jahr, jahr.lstrip('0') or '0'}:
			for i in range(len(s) + 1):
				for z in '0123456789':
					varianten.add(s[:i] + z + s[i:])
			for i in range(len(s)):
				varianten.add(s[:i] + s[i + 1:])
				for z in '0123456789':
					varianten.add(s[:i] + z + s[i + 1:])
			for i in range(len(s) - 1):
				varianten.add(s[:i] + s[i + 1] + s[i] + s[i + 2:])
		return {int(v) for v in varianten if len(v) == 4 and v[0] != '0'}

	@staticmethod
	def pruefe_edatum(item, spider=None):
		try:
			edatum = item.get('EDatum')
			if not edatum or item.get('EDatumGeprueft') == edatum:
				return
		except Exception:
			return
		akt_jahr = datetime.date.today().year
		if PipelineHelper.jahr_plausibel(edatum, akt_jahr) is not False:
			PipelineHelper._setze(item, 'EDatumGeprueft', edatum)
			return

		num = str(item.get('Num') or '')
		num_jahre = [int(j) for j in PipelineHelper.reJahrInNum.findall(num)]
		unten = max(num_jahre) if num_jahre else PipelineHelper.DATUM_MIN_JAHR
		oben = akt_jahr
		pdatum = item.get('PDatum')
		if PipelineHelper.jahr_plausibel(pdatum, akt_jahr):
			oben = int(pdatum[:4])
		match = PipelineHelper.reDatumPruefbar.match(edatum)
		rest = match.group('Rest') or ''
		kandidaten = sorted(k for k in PipelineHelper.jahr_varianten(match.group('Jahr')) if unten <= k <= oben)
		name = spider.name if spider is not None else '?'

		if len(kandidaten) == 1:
			neu = str(kandidaten[0]) + rest
			logger.error(f"{name}: Unplausibles Entscheiddatum {edatum} bei {num} auf {neu} korrigiert (Fenster {unten}-{oben}).")
			PipelineHelper._setze(item, 'EDatum', neu)
			aktion = 'korrigiert'
		else:
			neu = None
			logger.error(f"{name}: Unplausibles Entscheiddatum {edatum} bei {num} nicht eindeutig korrigierbar (Fenster {unten}-{oben}, Kandidaten {kandidaten}) -> verworfen, Ersatz PDatum {pdatum!r}.")
			try:
				del item['EDatum']
			except Exception:
				pass
			aktion = 'verworfen'
		PipelineHelper._setze(item, 'EDatumOriginal', edatum)
		PipelineHelper._setze(item, 'EDatumGeprueft', neu)
		if spider is not None:
			try:
				spider.crawler.stats.inc_value('edatum/' + aktion)
			except Exception:
				pass
			if not hasattr(spider, 'datumskorrekturen'):
				spider.datumskorrekturen = []
			spider.datumskorrekturen.append({'Num': num, 'original': edatum, 'neu': neu, 'aktion': aktion})

	@staticmethod
	def _setze(item, key, wert):
		try:
			item[key] = wert
		except Exception:
			pass

	# Sprache des HTML erkennen, Header ggf. davor setzen und schreiben

	WOERTER={ "de": ["der","die","das","ein","eine","einer","er","sie","ihn","hat","hatte","hätte","ist","war","sind"],"fr": ["le","lui","elle","je","on","vous","nous","leur","qui","quand","parce","que","faire","sont","vont"], "it": ["della","del","di","casi","una","al","questa","più","primo","grado","che","diritto","leggi","corte"]}
	
	#REGS={l: re.compile(r"\b(?:"+"|".join(WOERTER[l])+r")\b") for l in WOERTER}

	
	der=re.compile(r"\b(?:"+"|".join(WOERTER["de"])+r")\b")
	dfr=re.compile(r"\b(?:"+"|".join(WOERTER["fr"])+r")\b")
	dit=re.compile(r"\b(?:"+"|".join(WOERTER["it"])+r")\b")

	REGS={'de': der, 'fr': dfr, 'it': dit}

	# Unlesbare PDF-Textebene erkennen: Fehlt den eingebetteten Schriften die Zeichenzuordnung
	# (z.B. GE_Gerichte 2003-2008, BVGE 2007/2008), liefert pdfminer statt Buchstaben Platzhalter
	# der Form "(cid:12)". Als unlesbar gilt eine Seite mit mindestens PDF_CID_MIN Platzhaltern,
	# wenn es mehr Platzhalter als echte Woerter gibt. Einzelne Platzhalter (Symbolschrift fuer
	# Aufzaehlungszeichen) und Scans ohne Textebene loesen nicht aus.
	rePdfCid=re.compile(r"\(cid:\d+\)")
	rePdfWort=re.compile(r"[A-Za-zÀ-ÿ]{3,}")
	PDF_CID_MIN=50

	@classmethod
	def pdf_text_unlesbar(self, text):
		"""Prueft den mit pdfminer gelesenen Text einer PDF-Seite.
		Rueckgabe: (unlesbar, Anzahl Platzhalter, Anzahl echte Woerter)."""
		cid=len(self.rePdfCid.findall(text))
		woerter=len(self.rePdfWort.findall(self.rePdfCid.sub(" ",text)))
		return (cid>=self.PDF_CID_MIN and cid>woerter), cid, woerter
	
	reDOCTYPE=re.compile(r"<!DOCTYPE ")
	reHTML=re.compile("<html",re.IGNORECASE)
	reHEAD=re.compile("<head>",re.IGNORECASE)
	reBODY=re.compile("<body",re.IGNORECASE)
	reMETA=re.compile("<meta",re.IGNORECASE)
	reUTF=re.compile('charset="utf-8"',re.IGNORECASE)

	@classmethod
	def write_html(self,html_content, item, spider):
		lang=max(self.REGS, key=lambda key: len(self.REGS[key].findall(html_content)))
		item['Sprache']=lang

		doctype=self.reDOCTYPE.search(html_content)
		html=self.reHTML.search(html_content)
		head=self.reHEAD.search(html_content)
		body=self.reBODY.search(html_content)
		meta=self.reMETA.search(html_content)
		utf=self.reUTF.search(html_content)

		if body is None:
			html_content='<!DOCTYPE html><html lang="'+lang+'"><head><meta charset="utf-8"/></head><body>'+html_content+"</body></html>"
		elif utf is None:
			if meta:
				html_content=html_content[:meta.start()]+'<meta charset="utf-8"/>'+html_content[meta.start():]
			elif head:
				html_content=html_content[:head.span()[1]]+'<meta charset="utf-8"/>'+html_content[head.span()[1]:]
			else:
				html_content='<!DOCTYPE html><html lang="'+lang+'"><head><meta charset="utf-8"/></head>'+html_content+"</html>"
		else:
			if head is None:
				html_content='<!DOCTYPE html><html lang="'+lang+'"><head><meta charset="utf-8"/></head>'+html_content+"</html>"
			elif html is None:
				html_content='<!DOCTYPE html><html lang="'+lang+'">'+html_content+"</html>"
			elif doctype is None:
				html_content='<!DOCTYPE html>'+html_content

		html_pfad=PipelineHelper.file_path(item, spider)+".html"
		logger.info("html_pfad: "+html_pfad)
		# Die md5-Checksum bereits vorher berechnen, da das Abspeichern deferred erfolgt.
		buf=BytesIO(html_content.encode(encoding='UTF-8'))
		buf.seek(0)
		checksum=hashlib.md5(buf.getvalue()).hexdigest()
		buf.seek(0)
		MyFilesPipeline.common_store.persist_file(html_pfad, buf, info=None, spider=spider, meta=None, headers=None, item=item, ContentType='text/html', checksum=checksum)
		item['HTMLFiles']=[{'url': item['HTMLUrls'][0], 'path': html_pfad, 'checksum': checksum}]

	@staticmethod
	def is_pdf_body(body):
		"""Prueft, ob ein Bytes-Body ein valides PDF darstellt. Akzeptiert
		auch base64-kodierte PDFs (analog zur Logik in checkfile()).
		Kriterium: '%%EOF' muss in den letzten 1024 Bytes des (ggf.
		dekodierten) Bodys vorkommen. Wird von Retry-/Validierungs-
		Middlewares (OopsRetryMiddleware) genutzt, um abgebrochene
		oder falsch ausgelieferte PDFs zu erkennen."""
		if not body:
			return False
		# Direkter Check: PDF endet typischerweise auf '%%EOF' + optional CR/LF
		if b'%%EOF' in body[-1024:]:
			return True
		# Fallback: vielleicht base64-kodiert geliefert
		buf = BytesIO(body)
		ergebnis, neubuf = PipelineHelper.b64_decode(buf)
		if not ergebnis:
			return False
		decoded = neubuf.getvalue()
		return b'%%EOF' in decoded[-1024:]

	@staticmethod
	def b64_decode(buf):
		"""Base64/Base64URL-decode `ba` in place. True on success, False on failure."""

		if hasattr(buf, "getvalue"):
			data = bytes(buf.getvalue())
		else:
			data = bytes(buf.read())
		if data:
			data = re.sub(br"\s+", b"", data)  # ASCII-Whitespace entfernen
		# Leere Eingabe ist ungültig
		else:
			logger.error("kein Bytestring für base64")
			buf.seek(0)
			return False, buf
		# Padding ergänzen
		data += b"=" * (-len(data) % 4)

		# Zuerst Standard-Base64, dann (falls erlaubt) URL-safe versuchen
		try:
			out = base64.b64decode(data, validate=True)
		except (binascii.Error, ValueError):
			try:
				out = base64.b64decode(data, altchars=b"-_", validate=True)
			except (binascii.Error, ValueError):
				logger.warning("kein Base64")
				buf.seek(0)
				return False, buf
		return True, BytesIO(out)

	@staticmethod
	def checkfile(spider, path, buf, checksum,LogFlag):
		now_utc = datetime.datetime.utcnow()
		scrapedate = now_utc.strftime("%Y-%m-%d")
		scrapetime = now_utc.strftime("%H:%M:%S")
		buf.seek(0)
		neubuf=buf
		if path[-4:]=='.pdf':
			ende = buf.getvalue()[-10:]
			if not (b'%%EOF' in ende):
				logger.warning(f"Datei {path} enthält keine PDF-Endemarkierung in aber vielleiht base64: {ende.decode('iso-8859-1')}\n…")
				ergebnis, neubuf=PipelineHelper.b64_decode(buf)
				if ergebnis:
					logger.info(f"Datei {path} war base64")
					ende = buf.getvalue()[-10:]
			if not (b'%%EOF' in ende):		
				logger.error(f"Datei {path} enthält keine PDF-Endemarkierung in: {ende.decode('iso-8859-1')}, Datei: {buf.getvalue()[:30000]}\n…")
				if path in spider.files_written:
					del spider.files_written[path]
				return True, neubuf
		neubuf.seek(0)
		if checksum is None:
			checksum=hashlib.md5(neubuf.getvalue()).hexdigest()
			neubuf.seek(0)
		existiert_bereits=False
		if LogFlag and spider:
			neustatus='neu'
			last_change=None
			oldfile=spider.alt_scrape.get(path)
			if oldfile and oldfile.get('status')=='kaputt':
				# Der Konsolidierer hat diese Datei als auf dem Server fehlend markiert
				# (Feeder-404). Re-Upload ERZWINGEN: nie 'identisch', frisches Scrapedatum
				# (oben gesetzt), damit der Konsolidierer eine Index-Op erzeugt.
				neustatus="geaendert"
				# existiert_bereits bleibt False -> persist_file schreibt die Datei.
			elif oldfile and oldfile.get('checksum')==checksum:
				# Unveraendert: Scrapedate/Scrapetime uebernehmen, damit die
				# Datei (und die json-Checksum) ueber Laeufe hinweg stabil bleibt.
				if oldfile.get('scrapedate'):
					scrapedate=oldfile['scrapedate']
					# scrapetime kann fehlen (Items aus aelteren Laeufen) -> dann
					# ungesetzt lassen, keine erfundene Uhrzeit.
					scrapetime=oldfile.get('scrapetime')
				else:
					scrapedate='2023-01-01'
					scrapetime=None
				neustatus="identisch"
				existiert_bereits=True
			elif oldfile:
				neustatus="geaendert"
			rec={'checksum': checksum, "status": neustatus, "scrapedate": scrapedate}
			if scrapetime:
				rec['scrapetime'] = scrapetime
			if last_change:
				rec['last_change']=last_change
			if scrapetime:
				rec['scrapetime']=scrapetime
			spider.files_written[path]=rec
		return existiert_bereits, neubuf

	@staticmethod
	def file_path(item, spider=None):
		try:
			PipelineHelper.pruefe_edatum(item, spider)
			num=item['Num']
			logger.info('Geschäftsnummer: '+num)
			if 'forceID' in item and item['forceID']:
				# Der Spider hat eine eindeutige Dokument-ID vorgegeben
				# (z.B. aus dem PDF-Filename). Wird verwendet, wenn die
				# Kombination Geschäftsnummer + Datum mehrere unterschiedliche
				# Dokumente decken kann (mehrere Leitsatz-Auszüge desselben
				# Sammelentscheids beim ZH_Baurekurs). num/edatum gehen dann
				# nicht in den Pfad ein.
				filename=filenamechars.sub('-',item['forceID'])
			else:
				if num=="":
					if 'PDFUrls' in item:
						num+=item['PDFUrls'][0]
					if 'HTMLUrls' in item:
						num+=item['HTMLUrls'][0]
					if 'Titel' in item:
						num+=item['Titel']
					if 'Leitsatz' in item:
						num+=item['Leitsatz']
					if 'Rechtsgebiet' in item:
						num+=item['Rechtsgebiet']
					if 'VGericht' in item:
						num+=item['VGericht']
					if 'VKammer' in item:
						num+=item['VKammer']
					num=hashlib.md5(num.encode("UTF-8")).hexdigest()
				# "nodate" (Sentinel aus norm_datum, basis.py) und "" bedeuten "kein
				# Datum" und muessen wie fehlend behandelt werden, sonst greift der
				# PDatum-Fallback nie. Reihenfolge analog zur Datums-Aufloesung fuer
				# Suche/Anzeige; SDatum und Jahresgrenze bewusst nicht (die ID kennt
				# nur EDatum -> PDatum -> nodate).
				if 'EDatum' in item and item['EDatum'] and item['EDatum']!="nodate":
					edatum=item['EDatum']
				elif 'PDatum' in item and item['PDatum'] and item['PDatum']!="nodate":
					edatum=item['PDatum']
				else:
					edatum='nodate'
				filename=filenamechars.sub('-',num[:20])+"_"+filenamechars.sub('-',edatum)
			dir = "undefined"
			if spider:
				dir=spider.name
				logger.debug('Spider-Name: '+spider.name)
				prefix=item['Signatur']
			pfad=dir+"/"+prefix+"_"+filename
			logger.info('Pfad: '+pfad)
			return pfad
		except Exception as e:
			exc_type, exc_value, exc_traceback = sys.exc_info()
			logger.error("Unexpected error: " + repr(traceback.format_exception(exc_type, exc_value, exc_traceback)))
			raise

	@staticmethod
	def NC(string, replace="", info=None, warning=None, error=None):
		if string is None:
			if info:
				logger.info(info+ " [None found]")
			if warning:
				logger.warning(warning+ " [None found]")
			if error:
				logger.error(error+ " [None found]")
			string=replace
		return string.strip()

	@staticmethod
	def get_meta(item, spider,meta):
		PipelineHelper.pruefe_edatum(item, spider)
		meta['Spider']=spider.name
		meta['ScrapyJob']=spider.scrapy_job
		if 'Signatur' in item:
			meta['Signatur']=item['Signatur']
			meta['Kanton']=item['Signatur'][:2]
		if 'EDatum' in item:
			meta['Entscheiddatum']=item['EDatum']
		if 'Num' in item:
			meta['Geschaeftsnummer']=filenamechars.sub('-',item['Num'])
		if 'PDFFiles' in item and item['PDFFiles']:
			meta['PDF']='PDF'
		if 'HTMLFiles' in item and item['HTMLFiles']:
			meta['HTML']='HTML'
		logger.debug("Meta: "+json.dumps(meta))

	@staticmethod
	def xml_add_element(parent, key, value):
		element = etree.Element(key)
		element.text=value
		parent.append(element)
		return element


	@staticmethod
	def make_json(item,spider,pfad,zweitnum):
		PipelineHelper.pruefe_edatum(item, spider)
		eintrag={}
		eintrag['Signatur']=item['Signatur']
		eintrag['Spider']=spider.name
		if 'Sprache' in item:
			eintrag['Sprache']=item['Sprache']
		akt_jahr=datetime.datetime.today().year
		if 'EDatum' in item and item['EDatum'] and item['EDatum']!="nodate" and int(item['EDatum'][:4])<=akt_jahr:
			eintrag['Datum']=item['EDatum']
		elif 'PDatum' in item and item['PDatum']  and item['PDatum']!="nodate" and int(item['PDatum'][:4])<=akt_jahr:
			eintrag['Datum']=item['PDatum']
		elif 'SDatum' in item and item['SDatum']  and item['SDatum']!="nodate" and int(item['SDatum'][:4])<=akt_jahr:
			eintrag['Datum']=item['SDatum']
		else:
			eintrag['Datum']=spider.ERSATZDATUM
		if len(eintrag['Datum'])==4:
			eintrag['Datum']+="-01-01"

		now_utc = datetime.datetime.utcnow()
		scrapedate = now_utc.strftime("%Y-%m-%d")
		scrapetime = now_utc.strftime("%H:%M:%S")
		if 'HTMLFiles' in item and item['HTMLFiles']:
			# Scrapedate/Scrapetime aus dem Alt-Dict uebernehmen, wenn die Datei
			# unveraendert ist -- sonst wandert die json-Checksum bei jedem Lauf.
			path=item['HTMLFiles'][0]['path']
			oldfile=spider.alt_scrape.get(path)
			if oldfile and oldfile.get('checksum')==item['HTMLFiles'][0]['checksum']:
				if oldfile.get('scrapedate'):
					scrapedate=oldfile['scrapedate']
					scrapetime=oldfile.get('scrapetime')
				else:
					scrapedate='2023-01-01'
					scrapetime=None
			eintrag['HTML']={'Datei': item['HTMLFiles'][0]['path'], 'URL': item['HTMLFiles'][0]['url'], 'Checksum': item['HTMLFiles'][0]['checksum']}
		if 'PDFFiles' in item and item['PDFFiles']:
			# Scrapedate/Scrapetime aus dem Alt-Dict uebernehmen, wenn die Datei
			# unveraendert ist -- sonst wandert die json-Checksum bei jedem Lauf.
			path=item['PDFFiles'][0]['path']
			oldfile=spider.alt_scrape.get(path)
			if oldfile and oldfile.get('checksum')==item['PDFFiles'][0]['checksum']:
				if oldfile.get('scrapedate'):
					scrapedate=oldfile['scrapedate']
					scrapetime=oldfile.get('scrapetime')
				else:
					scrapedate='2023-01-01'
					scrapetime=None
			if not 'PDFUrls' in item:
				logger.error(f"Item {item['Num']} hat keine PDFUrls in make_json aber PDFFiles: {json.dumps(item)} in make_json.")
				eintrag['PDF']={'Datei': item['PDFFiles'][0]['path'], 'URL': item['PDFFiles'][0]['url'], 'Checksum': item['PDFFiles'][0]['checksum']}
			else:
				eintrag['PDF']={'Datei': item['PDFFiles'][0]['path'], 'URL': item['PDFUrls'][0], 'Checksum': item['PDFFiles'][0]['checksum']}
		eintrag['Scrapedate']=scrapedate
		if scrapetime:
			eintrag['Scrapetime']=scrapetime
		if 'Nums' in item:
			eintrag['Num']=item['Nums']+zweitnum		
		elif 'Num3' in item:
			eintrag['Num']=[item['Num'],item['Num2'], item['Num3']]+zweitnum		
		elif 'Num2' in item:
			eintrag['Num']=[item['Num'],item['Num2']]+zweitnum
		else:
			eintrag['Num']=[item['Num']]+zweitnum
		if len(eintrag['Num'])==1 and eintrag['Num'][0]=='':
			spider.numliste[pfad]=[]
		else:
			spider.numliste[pfad]=eintrag['Num']
			logger.info("Trage für "+pfad+" ein: "+json.dumps(eintrag['Num']))
		# über die Sprache iterieren
		kopfzeile=[]
		missing=[]
		meta=[]
		signatur=item['Signatur']
		spider_entries=spider.gerichte[spider.name]
		metamatches=[e for e in spider_entries if e['Signatur']==signatur]
		if len(metamatches)>1:
			logger.error("Mehrere Einträge für Signatur "+signatur+": "+json.dumps(metamatches))
		elif len(metamatches)==0:
			logger.error("Keine Einträge für Signatur "+signatur)
		else:
			metamatch=metamatches[0]
			for sp in spider.kantone: # Schleife über die Sprachen
				# Nur wenn die Daten vorhanden in dieser Sprache vorhanden sind...
				if metamatch['Stufe 2 '+sp]:
					anzeige=(spider.kanton[sp]+" " if spider.kanton_kurz!="CH" else "")
					if 'Upload' in item and item['Upload']==True and 'VGericht' in item:
						anzeige += item['VGericht']
						if 'VKammer' in item:
							anzeige += ' ' + item['VKammer']
					else:
						anzeige+=metamatch['Stufe 2 '+sp]+(" "+metamatch['Stufe 3 '+sp] if metamatch['Stufe 3 '+sp] else "")
					if 'EDatum' in item and item['EDatum'] and item['EDatum']!="nodate":
						if len(item['EDatum'])==10:
							anzeige+=" "+item['EDatum'][8:10]+"."+item['EDatum'][5:7]+"."+item['EDatum'][0:4]
						else:
							anzeige+=" "+item['EDatum']
					elif 'PDatum' in item and item['PDatum'] and item['PDatum']!="nodate":
						if len(item['PDatum'])==10:
							anzeige+=" "+item['PDatum'][8:10]+"."+item['PDatum'][5:7]+"."+item['PDatum'][0:4]
						else:
							anzeige+=" "+item['PDatum']
						anzeige+=" ("+spider.translation['publiziert'][sp]+")"
					if not "noNumDisplay" in item or not item['noNumDisplay']:
						anzeige+=" "+item['Num']
					if 'Num2' in item:
						anzeige+=" ("+item['Num2']+")"
					kopfzeile.append({'Sprachen': [sp], 'Text': anzeige})
				else:
					missing.append(sp)
			logger.debug("Eintrag: "+json.dumps(eintrag)+", missing: "+json.dumps(missing)+ ", kopfzeile: "+json.dumps(kopfzeile)+", metamatch: "+json.dumps(metamatch))
			kopfzeile[0]['Sprachen']+=missing
			logger.debug("Setze Kopfzeile auf: "+json.dumps(kopfzeile))
			eintrag['Kopfzeile']=kopfzeile
		
			gesamttext=""
			for sp in spider.kantone:
				text=spider.kanton[sp]+" "+metamatch['Stufe 2 '+sp]+" "+metamatch['Stufe 3 '+sp]
				meta.append({'Sprachen': [sp], 'Text': text })
				gesamttext+="#"+text
		
			alle_meta=""	
			if 'VGericht' in item and item['VGericht'] and not(item['VGericht'] in gesamttext):
				alle_meta=item['VGericht']
			if 'VKammer' in item and item['VKammer'] and not(item['VKammer'] in gesamttext):
				alle_meta+=(" " if alle_meta else "") + item['VKammer']
			if alle_meta:
				meta.append({'Sprachen': ['de', 'fr', 'it'], 'Text': alle_meta})
			eintrag['Meta']=meta
			

		abstract=[]
		missing=[]
		# Falls es sprachabhängige Abstracts gibt:
		for sp in spider.kantone:
			if 'Abstract_'+sp in item:
				abstract.append({'Sprachen': [sp], 'Text': item['Abstract_'+sp]})
			else:
				missing.append(sp)
		if len(abstract)>0:
			abstract[0]['Sprachen']+=missing
		else:
			abstracts=[]
			if 'Titel' in item and item['Titel']:
				abstracts.append(item['Titel'])
			if 'Abstract' in item and item['Abstract']:
				abstracts.append(item['Abstract'])
			if 'Leitsatz' in item and item['Leitsatz']:
				abstracts.append(item['Leitsatz'])
			elif 'LeitsatzKurz' in item and item['LeitsatzKurz']:
				abstracts.append(item['LeitsatzKurz'])
			if 'Normen' in item and item['Normen']:
				abstracts.append(item['Normen'])
			if 'Rechtsgebiet' in item and item['Rechtsgebiet']:
				abstracts.append(item['Rechtsgebiet'])
			if len(abstracts)>0:
				abstract.append({'Sprachen': list(spider.kantone), 'Text': " | ".join(abstracts)})
		if len(abstract)>0:
			eintrag['Abstract']=abstract
		checksum = hashlib.md5(json.dumps(eintrag).encode('UTF-8')).hexdigest()
		eintrag['ScrapyJob']=spider.scrapy_job
		eintrag['Zeit UTC']=datetime.datetime.now().strftime("%d.%m.%Y %H:%M:%S")
		eintrag['Checksum']=checksum
		
		return json.dumps(eintrag), checksum

	@staticmethod
	def make_xml(item,spider):
		PipelineHelper.pruefe_edatum(item, spider)
		root = etree.Element('Entscheid')
		meta = etree.Element('Metainfos')
		root.append(meta)
		PipelineHelper.xml_add_element(meta,'Signatur',item['Signatur'])
		PipelineHelper.xml_add_element(meta,'Spider',spider.name)
		#PipelineHelper.xml_add_element(meta,'Job',spider.scrapy_job)
		PipelineHelper.xml_add_element(meta,'Kanton',item['Signatur'][:2].lower())
		if spider.ebenen > 1 and 'Gericht' in item:
			PipelineHelper.xml_add_element(meta,'Gericht',item['Gericht'])
		if spider.ebenen > 2 and 'Kammer' in item:
			PipelineHelper.xml_add_element(meta,'Kammer',item['Kammer'])
		if 'Num' in item:
			PipelineHelper.xml_add_element(meta,'Geschaeftsnummer',item['Num'])
		if 'Num2' in item:
			PipelineHelper.xml_add_element(meta,'Geschaeftsnummer',item['Num2'])
		if 'EDatum' in item:
			PipelineHelper.xml_add_element(meta,'EDatum',item['EDatum'])
		if 'PDFFiles' in item and item['PDFFiles']:
			pdffile=PipelineHelper.xml_add_element(meta,'PDFFile',item['PDFFiles'][0]['path'])
			pdffile.set('Checksum',item['PDFFiles'][0]['checksum'])
			if not 'PDFUrls' in item:
				logger.error(f"Item {item['Num']} hat keine PDFUrls in make_xml.")
				pdffile.set('URL',item['PDFFiles'][0]['url'])
			else:
				pdffile.set('URL',item['PDFUrls'][0])
		if 'HTMLFiles' in item and item['HTMLFiles']:
			htmlfile=PipelineHelper.xml_add_element(meta,'HTMLFile',item['HTMLFiles'][0]['path'])
			htmlfile.set('Checksum',item['HTMLFiles'][0]['checksum'])
			htmlfile.set('URL',item['HTMLFiles'][0]['url'])
		if 'Sprache' in item:
			PipelineHelper.xml_add_element(meta,'Sprache',item['Sprache'])
		elif spider.kantonssprachen[item['Signatur'][:2]]:
			PipelineHelper.xml_add_element(meta,'Sprache',spider.kantonssprachen[item['Signatur'][:2]])

		treffer = etree.Element('Treffer')
		root.append(treffer)
		quelle = etree.Element('Quelle')
		treffer.append(quelle)
		if 'Gerichtsbarkeit' in item:
			PipelineHelper.xml_add_element(quelle,'Gerichtsbarkeit',item['Gerichtsbarkeit'])
		if 'VGericht' in item:
			PipelineHelper.xml_add_element(quelle,'Gericht',item['VGericht'])
		elif 'Gericht' in item:
			PipelineHelper.xml_add_element(quelle,'Gericht',item['Gericht'])
		if 'VKammer' in item:
			PipelineHelper.xml_add_element(quelle,'Kammer',item['VKammer'])
		elif 'Kammer' in item:
			PipelineHelper.xml_add_element(quelle,'Kammer',item['Kammer'])
		if 'Num' in item:
			PipelineHelper.xml_add_element(quelle,'Geschaeftsnummer',item['Num'])
		if 'EDatum' in item:
			PipelineHelper.xml_add_element(quelle,'EDatum',item['EDatum'])
		if 'PDFFiles' in item and item['PDFFiles']:
			PipelineHelper.xml_add_element(quelle,'PDF','')
		if 'HTMLFiles' in item and item['HTMLFiles']:
			PipelineHelper.xml_add_element(quelle,'HTML','')

		kurz = etree.Element('Kurz')
		treffer.append(kurz)
		if 'Titel' in item:
			PipelineHelper.xml_add_element(kurz,'Titel',item['Titel'])
		if 'Leitsatz' in item:
			PipelineHelper.xml_add_element(kurz,'Leitsatz',item['Leitsatz'])
		if 'Rechtsgebiet' in item:
			PipelineHelper.xml_add_element(kurz,'Rechtsgebiet',item['Rechtsgebiet'])
		if 'Entscheidart' in item:
			PipelineHelper.xml_add_element(kurz,'Entscheidart',item['Entscheidart'])
		sonst = etree.Element('Sonst')
		treffer.append(sonst)
		if 'PDatum' in item:
			PipelineHelper.xml_add_element(sonst,'PDatum',item['PDatum'])
		if 'Weiterzug' in item:
			PipelineHelper.xml_add_element(sonst,'Weiterzug',item['Weiterzug'])
		source = etree.Element('Source')
		treffer.append(source)
		if 'DocID' in item:
			PipelineHelper.xml_add_element(source,'DocID',item['DocID'])
		if 'PdfUrl' in item:
			PipelineHelper.xml_add_element(source,'PdfUrl',item['PdfUrl'][0])
		if 'HtmlUrl' in item:
			PipelineHelper.xml_add_element(source,'HtmlUrl',item['HtmlUrl'][0])
#		if 'Raw' in item:
#			PipelineHelper.xml_add_element(source,'Raw',etree.CDATA(item['Raw'].replace("<","(").replace(">",")")))

		xml_content = '<?xml version="1.0" encoding="UTF-8"?><?xml-stylesheet type="text/xsl" href="/Entscheid.xsl"?>\n'
		xml_content = xml_content+str(etree.tostring(root, pretty_print=True),"ascii")
		return xml_content

	@staticmethod
	def gen_sitemap(files):
		dateien=[]
		datum = datetime.datetime.now().strftime("%Y-%m-%d")
		root=None
		zahl=0
		for f in files:
			if root is None:
				root = etree.Element('urlset')
				root.set('xmlns', 'http://www.sitemaps.org/schemas/sitemap/0.9')
			if not(files[f]['status']=='nichtmehrda' or f[-5:]=='.json'):
				zahl+=1
				url = etree.Element('url')
				root.append(url)
				entscheid=pathlib.Path(f).stem
				PipelineHelper.xml_add_element(url,'loc','https://entscheidsuche.ch/view/'+entscheid)
				if not('last_change' in files[f]):
					PipelineHelper.xml_add_element(url,'lastmod',datum)
				if zahl>49998:
					dateien.append('<?xml version="1.0" encoding="UTF-8"?>'+str(etree.tostring(root, pretty_print=True),"ascii"))
					root=None
					zahl=0
		if zahl>0:
			dateien.append('<?xml version="1.0" encoding="UTF-8"?>'+str(etree.tostring(root, pretty_print=True),"ascii"))
		return dateien

	@staticmethod
	def mydumps(x):
		ergebnis=[]
		if isinstance(x,dict):
			for i in x:
				if isinstance(i,bytes):
					j=i.decode('ascii')
				else:
					j=str(i)
				ergebnis.append("'"+j+"': "+PipelineHelper.mydumps(x[i]))
			return("{"+", ".join(ergebnis)+"}")
		elif isinstance(x,(list,tuple)):
			for i in x:
				ergebnis.append(PipelineHelper.mydumps(i))
			return("["+", ".join(ergebnis)+"]")
		elif isinstance(x,str):
			return('"'+x+'"')
		elif isinstance(x,bytes):
			return("b'"+x.decode('ascii',"replace")+"'")
		elif isinstance(x,NoneType):
			return("<None>")
		else:
			return("<Unknown>")

		


class MyFilesPipeline(FilesPipeline):
	common_store=None

	STORE_SCHEMES = {
		'': FSFilesStore,
		'file': FSFilesStore,
		's3': MyS3FilesStore,
		'gs': GCSFilesStore,
		'ftp': FTPFilesStore,
		'sftp': SFTPFilesStore
	}
	
	def __init__(self, store_uri=None, download_func=None, settings=None):
		if not store_uri:
			logger.info("keine store_uri gesetzt")
			if isinstance(settings, dict) or settings is None:
				settings = Settings(settings)
			if settings:
				store_uri=settings['FILES_STORE']
			else:
				logger.error("keine Store_uri gesetzt und auch kein settings-Parameter übergeben")
			raise NotConfigured

		super().__init__(store_uri, download_func=download_func, settings=settings)
	
	
	@classmethod
	def from_settings(cls, settings):
		s3store = cls.STORE_SCHEMES['s3']
		s3store.AWS_ACCESS_KEY_ID = settings['AWS_ACCESS_KEY_ID']
		s3store.AWS_SECRET_ACCESS_KEY = settings['AWS_SECRET_ACCESS_KEY']
		s3store.AWS_ENDPOINT_URL = settings['AWS_ENDPOINT_URL']
		s3store.AWS_REGION_NAME = settings['AWS_REGION_NAME']
		s3store.AWS_USE_SSL = settings['AWS_USE_SSL']
		s3store.AWS_VERIFY = settings['AWS_VERIFY']
		s3store.POLICY = settings['FILES_STORE_S3_ACL']

		gcs_store = cls.STORE_SCHEMES['gs']
		gcs_store.GCS_PROJECT_ID = settings['GCS_PROJECT_ID']
		gcs_store.POLICY = settings['FILES_STORE_GCS_ACL'] or None

		ftp_store = cls.STORE_SCHEMES['ftp']
		ftp_store.FTP_USERNAME = settings['FTP_USER']
		ftp_store.FTP_PASSWORD = settings['FTP_PASSWORD']
		ftp_store.USE_ACTIVE_MODE = settings.getbool('FEED_STORAGE_FTP_ACTIVE')

		sftp_store = cls.STORE_SCHEMES['sftp']
		sftp_store.SFTP_USERNAME = settings['SFTP_USERNAME']
		sftp_store.SFTP_PASSWORD = settings['SFTP_PASSWORD']

		store_uri = settings['FILES_STORE']
		store = cls(store_uri, settings=settings)
		return store

	def _get_store(self, uri):
		if os.path.isabs(uri):  # to support win32 paths like: C:\\some\dir
			scheme = 'file'
		else:
			scheme = urlparse(uri).scheme
		store_cls = self.STORE_SCHEMES[scheme]
		store=store_cls(uri)
		MyFilesPipeline.common_store=store.instanz
		if MyFilesPipeline.common_store:
			logger.info("Store instanz gesetzt")
		else:
			logger.error("Store instanz war None")
		return store


	def file_path(self, request, response=None, info=None, item=None):
		if item is None:
			item=request.meta['item']
		return PipelineHelper.file_path(item, info.spider if info is not None else None)+".pdf"

	def get_media_requests(self, item, info):
		if "ProxyUrls" in item and item["ProxyUrls"]:
			if "PDFUrls" in item:
				logger.info(f"Proxy für {item['Num']}, {item['PDFUrls'][0]} verwenden.")
				urls = item["ProxyUrls"]
				logger.info("ProxyUrls: "+json.dumps(item["ProxyUrls"]))
			else:
				logger.error(f"Kein PDFUrls in {item['Num']}, {json.dumps(item)} in get_media_requests")
		else:
			urls = item[self.files_urls_field] if self.files_urls_field in item else []
			
		meta={'item':item}
		
		if "PDFPosts" in item and item["PDFPosts"]:
			method="POST"
			body=item["PDFPosts"][0]
		else:
			method="GET"
			body=None

		if "PDFHeaders" in item and item["PDFHeaders"]:
			headers=item["PDFHeaders"]
			logger.info(f"get_media_requests: PDFHeaders ist gesetzt und wird übernommen: {headers}")
			meta['zyte_api_automap'] = True
			meta['referrer_policy'] = "no-referrer-when-downgrade"
		else:
			headers=None

		if "CookieJar" in item:
			jar_id=item['CookieJar']
			meta['cookiejar']=jar_id
			logger.info(f"CookieJar für PDF: {jar_id}")

		# Zyte-Smart-Proxy-Session pro Item durchreichen, wenn vom Spider
		# gesetzt (Rotation ueber BasisSpider.apply_rotation).
		if "ZyteSession" in item and item["ZyteSession"]:
			zyte = dict(meta.get("zyte_api") or {})
			zyte["session"] = {"id": item["ZyteSession"]}
			zyte["httpResponseHeaders"] = True
			meta["zyte_api"] = zyte

		# Opt-in fuer OopsRetryMiddleware (Retry bei kaputten PDF-Antworten).
		if item.get("OopsRetry"):
			meta["oops_retry"] = True

		requests=[scrapy.Request(url=u, headers=headers, method=method, body=body, meta=meta, dont_filter=True) for u in urls]
		return requests


	def _log_exception(self, result):
		# MediaPipeline._log_exception loggt jede Exception per
		# logger.exception() als ERROR mit Traceback. Bei FileException
		# ist das redundant: die zugehörigen WARNINGs werden bereits in
		# FilesPipeline.media_failed/media_downloaded erzeugt
		# (`File (code: 500)`, `File (error)`, `File (unknown-error)`).
		# Echte 500er-Fehler bleiben über die RetryMiddleware
		# (`Gave up retrying ... 500 Internal Server Error`) als ERROR
		# sichtbar. Andere Exceptions (z.B. Bugs in file_downloaded)
		# werden weiterhin vollständig geloggt.
		if isinstance(result.value, FileException):
			return result
		return super()._log_exception(result)


	def file_downloaded(self, response, request, info=None, item=None):
		if item is None:
			item=request.meta['item']
			logger.debug('item in file_downloaded gesetzt')
		else:
			logger.debug('item war in file_downloaded bereits gesetzt')
		path = self.file_path(request, response, info, item=item)

		# Swisslex (BL_Gerichte) liefert für ältere Entscheide über
		# GetFacsimile mit HTTP 200 einen HTML-Body statt eines PDFs.
		# Wenn die Antwort nicht mit der PDF-Magic-Bytes-Sequenz beginnt,
		# behandeln wir den Download als Fehlschlag. Damit bleibt
		# item['PDFFiles'] leer; in MyWriterPipeline greift dann der
		# bestehende pdf_da=False-Pfad, und das Item wird ausschliesslich
		# mit dem in parse_document bereits geschriebenen HTML
		# weiterverarbeitet.
		if path[-4:] == '.pdf' and not response.body[:5] == b'%PDF-':
			ct = response.headers.get(b'Content-Type', b'').decode('latin-1', 'ignore')
			head = response.body[:80].decode('latin-1', 'ignore').replace('\r', '').replace('\n', ' ')
			logger.warning(
				f"{path}: Antwort ist kein PDF "
				f"(Content-Type={ct!r}, Anfang={head!r}). Wird als Fehlschlag gewertet."
			)
			raise FileException('not_a_pdf')

		# Textebene der ersten Seite pruefen (alle Spider). Ist sie unlesbar (siehe
		# PipelineHelper.pdf_text_unlesbar) und wurde zum Entscheid bereits ein HTML
		# geschrieben, wird das PDF wie oben als Fehlschlag gewertet: item['PDFFiles']
		# bleibt leer und der Entscheid wird nur mit dem HTML weiterverarbeitet.
		# Ohne HTML bleibt das PDF erhalten (sonst ginge der Entscheid verloren); es gibt
		# dann nur eine Warnung. Fehler von pdfminer duerfen den Download nicht kippen.
		erste_seite = None
		if path[-4:] == '.pdf':
			try:
				from pdfminer.high_level import extract_text
				erste_seite = extract_text(BytesIO(response.body), maxpages=1) or ''
			except Exception as e:
				logger.warning(f"{path}: Textebene konnte nicht geprüft werden: {e}")
			if erste_seite is not None:
				unlesbar, cid, woerter = PipelineHelper.pdf_text_unlesbar(erste_seite)
				if unlesbar:
					if 'HTMLFiles' in item and item['HTMLFiles']:
						logger.warning(
							f"{path}: PDF-Text unlesbar ({cid} Platzhalter, {woerter} Wörter auf Seite 1). "
							f"HTML vorhanden, PDF wird verworfen."
						)
						raise FileException('pdf_text_unlesbar')
					logger.warning(
						f"{path}: PDF-Text unlesbar ({cid} Platzhalter, {woerter} Wörter auf Seite 1). "
						f"Kein HTML vorhanden, PDF wird trotzdem gespeichert."
					)

		# CH_UNIBE (historische BGE): Urteilsdatum aus der ersten PDF-Seite
		# nachziehen, wenn der Spider das Flag gesetzt hat. Das PDF liegt hier
		# bereits vor (kein Zweitabruf). forceID = Fundstelle -> der oben
		# berechnete 'path' haengt NICHT von EDatum ab, daher keine Pfad-Korrektur.
		# Das korrigierte EDatum landet ueber MyWriterPipeline (Prio 100) in der
		# JSON/XML-Ausgabe. Fehler hier duerfen den PDF-Download nicht kippen.
		if item.get('PDFDatumPruefen') and response.body[:5] == b'%PDF-' \
				and info is not None and getattr(info, 'spider', None) is not None:
			try:
				from NeueScraper.spiders.CH_UNIBE import datum_aus_text
				from pdfminer.high_level import extract_text
				text = erste_seite if erste_seite is not None else (extract_text(BytesIO(response.body), maxpages=1) or '')
				mband = re.match(r'BGE (\d+)', item.get('Num', ''))
				if mband:
					item['EDatum'] = datum_aus_text(
						text, int(mband.group(1)), info.spider
					)
				# Sprache aus dem Text bestimmen (Stopwort-Heuristik de/fr/it wie
				# in write_html). Nur setzen, wenn es einen klaren Treffer gibt;
				# sonst bleibt sie leer -> Feeder faellt auf Tika zurueck. Damit
				# bekommen PDF-Scans eine autoritative Sprache statt Tika-Fehltreffer.
				if text and not item.get('Sprache'):
					treffer = {k: len(r.findall(text)) for k, r in PipelineHelper.REGS.items()}
					best = max(treffer, key=treffer.get)
					if treffer[best] > 0:
						item['Sprache'] = best
			except Exception as e:
				logger.warning(
					"PDF-Datum nachziehen fehlgeschlagen für %s: %s"
					% (item.get('Num'), e)
				)

		ContentType='application/pdf' if path[-4:]=='.pdf' else None
		checksum = hashlib.md5(response.body).hexdigest()
		buf = BytesIO(response.body)
		self.common_store.persist_file(path, buf, info, item=item, ContentType=ContentType) # Parameter item wurde hinzugefügt. store muss dazu angepasst werden (wurde hier für S3 getan)
		return checksum


