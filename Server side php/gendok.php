<?php
// Liest HTML-Dokument aus und baut die Metadaten ein:

// Errorreporting vorübergehend an:
ini_set('display_errors', 'On');
ini_set('display_startup_errors', 'On');
ini_set('error_log', '/home/entsche1/public_html/php-error.log');
error_reporting(E_ALL);


if (!isset($_GET['doc']) || !is_string($_GET['doc'])) {
    die('No document specified.');
}
$doc = $_GET['doc'];

// Zugriffsschutz: Es werden nur Dateien unterhalb von entscheide/docs gelesen.
// realpath() löst ".." und Symlinks auf; liegt das Ergebnis nicht unter dem
// docs-Verzeichnis neben diesem Skript (oder existiert die Datei nicht),
// wird abgebrochen.
$docsRoot = realpath(__DIR__ . '/docs');
$jsonFilePath = ($docsRoot === false) ? false : realpath($docsRoot . '/' . $doc . '.json');
$htmlFilePath = ($docsRoot === false) ? false : realpath($docsRoot . '/' . $doc . '.html');

if ($jsonFilePath === false || $htmlFilePath === false
    || strpos($jsonFilePath, $docsRoot . DIRECTORY_SEPARATOR) !== 0
    || strpos($htmlFilePath, $docsRoot . DIRECTORY_SEPARATOR) !== 0) {
    http_response_code(404);
    die('Document not found.');
}

// Kantonskürzel für das Wappen: nur zwei Buchstaben zulassen
$canton = substr($doc,0,2);
if (!preg_match('/^[A-Za-z]{2}$/', $canton)) $canton = 'CH';

// Read and decode the JSON file
$data = json_decode(file_get_contents($jsonFilePath), true);

if ($data === null) {
	trigger_error("JSON decode error or file not found.", E_USER_NOTICE);
	echo 'JSON decode error or file not found.';
    die('JSON decode error or file not found.');
}


$lang = substr($_SERVER['HTTP_ACCEPT_LANGUAGE'], 0, 2);
if(!in_array($lang, array('de','fr','it'))) $lang="de";

if($lang==="fr") $title="Recherche d'arrêts";
else $title="Entscheidsuche";

$kopfzeile="";
$meta="";
$abstract="";
$datum=$data['Datum'];
if(preg_match('/[0-9]{4}-[0-9]{2}-[0-9]{2}/',$datum)) $datum=substr($datum,8,2) . "." . substr($datum,5,2) . "." . substr($datum,0,4);

if (isset($data['Kopfzeile']) && is_array($data['Kopfzeile'])) {
    foreach ($data['Kopfzeile'] as $zeile) {
        if (in_array($lang,$zeile['Sprachen'])) {
            $kopfzeile = $zeile['Text'];
            break;
        }
    }
}

if (isset($data['Meta']) && is_array($data['Meta'])) {
    foreach ($data['Meta'] as $eintrag) {
        if (in_array($lang,$eintrag['Sprachen'])) {
            if($meta) $meta .= $eintrag['Text'];
            else $meta = $eintrag['Text'];
        }
    }
}

if (isset($data['Abstract']) && is_array($data['Abstract'])) {
    foreach ($data['Abstract'] as $eintrag) {
        if (in_array($lang,$eintrag['Sprachen'])) {
            $abstract = $eintrag['Text'];
            break;
        }
    }
}


// Read the HTML file
$htmlContent = file_get_contents($htmlFilePath);
if ($htmlContent === false) {
    die('HTML file not found or error reading file.');
}

$bodypos=strpos($htmlContent,"<body>");

if ($bodypos){
	$htmlContent=substr($htmlContent,$bodypos+6);
}

// Start an output buffer to capture the table
ob_start();

header('Content-Type: text/html');

?>
<!doctype html>
<html lang="<?= $lang ?>">
	<head>
		<meta charset="utf-8">
		<meta http-equiv="X-UA-Compatible" content="IE=edge">
		<meta name="viewport" content="width=device-width,initial-scale=1">
		<meta property="og:title" content="Entscheidsuche Recherche d'arrêts"/>
		<meta property="og:image" content="https://entscheidsuche.ch/entscheidsuche.png"/>
		<meta property="og:description" content="Das frei zugängliche Portal entscheidsuche.ch bietet eine Suche in allen publizierten Gerichtsurteilen von Schweizer Gerichten aller Instanzen. Le portail entscheidsuche.ch, accessible gratuitement, permet d'effectuer des recherches dans tous les arrêts publiés de tribunaux suisses, de toutes les instances."/>
		<meta property="og:url" content="https://entscheidsuche.ch/"/>
		<link rel="icon" type="image/png" sizes="32x32" href="/fav-icon-blue.png">
		<title><?= $kopfzeile ?> – <?= $title ?></title>
		<style>
        @media (max-width: 800px) {
            h1 {
                font-size: medium; /* Kleinerer Schriftgrad für kleinere Bildschirme */
            }
        }

        @media (max-width: 500px) {
            h1 {
                font-size: small; /* Noch kleinerer Schriftgrad für sehr kleine Bildschirme */
            }
        }
        @media print {
            .logo-screen {
                display: none; /* Versteckt das weiße Logo beim Drucken */
            }
            .logo-print {
                display: block !important; /* Zeigt das schwarze Logo beim Drucken */
            }
        }
    	</style>
	</head>
	<body>
		<div style="background-color: #6183ec; display: flex; align-items: center; justify-content: space-between; padding: 20px; flex-wrap: wrap;">
        	<a href="https://entscheidsuche.ch" style="flex: 1; max-width: 20%; min-width: 50px; height: auto; display: flex; align-items: center;">
        		<img src="/bild/logo-white.png" class="logo-screen" style="flex: 1; max-width: 100%; min-width: 10%; height: auto;">
        		<img src="/bild/logo-black.png" class="logo-print" style="display: none; flex: 1; max-width: 100%; min-width: 10%; height: auto;">
        	</a>

        	<div style="flex: 8; text-align: center; padding: 0 10px; min-width: 60%; box-sizing: border-box;">
            	<h1 style="color: white; margin: 0; font-size: large; overflow: hidden; text-overflow: ellipsis;">
					<?= $kopfzeile ?>
				</h1>
	            <p style="color: white; margin: 0;">
					<?= $meta ?>  <?= $datum ?>
				</p>
			</div>
    		<img src="/bild/cantons/<?= $canton ?>.png" style="flex: 1; max-width: 3%; min-width: 30px; height: auto;">
		</div>
		<div style="background-color: #c2e3fc;padding: 5px;">
			<i><?= $abstract ?></i>
		</div>
		<hr>
	</body>
</html>

<?php
// Capture the table HTML and prepend it to the existing HTML content
$startHtml = ob_get_clean();
// $modifiedHtml = $tableHtml . $htmlContent;

// Output the modified HTML
echo $startHtml . $htmlContent;

?>
