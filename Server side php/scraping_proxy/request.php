<?php
// reverse_proxy.php
declare(strict_types=1);

// === Konfiguration ===
$EXPECTED_SCRAPEKEY = '47114712schluessel4714';

// --- nur GET/POST zulassen ---
$method = $_SERVER['REQUEST_METHOD'] ?? 'GET';
if (!in_array($method, ['GET','POST'], true)) {
    http_response_code(405);
    header('Allow: GET, POST');
    echo 'Only GET and POST are supported';
    exit;
}

// --- Helper: Header einsammeln ---
if (!function_exists('getallheaders')) {
    function getallheaders(): array {
        $headers = [];
        foreach ($_SERVER as $name => $value) {
            if (strpos($name, 'HTTP_') === 0) {
                $key = str_replace(' ', '-', ucwords(strtolower(str_replace('_', ' ', substr($name, 5)))));
                $headers[$key] = $value;
            } elseif (in_array($name, ['CONTENT_TYPE','CONTENT_LENGTH'], true)) {
                $key = str_replace('_', '-', ucwords(strtolower($name), '_'));
                $headers[$key] = $value;
            }
        }
        return $headers;
    }
}

// --- stub/scrapekey aus Query/Body holen und aus Payload entfernen ---
$qsParams   = $_GET;
$postParams = $_POST; // bei form-urlencoded/multipart gefüllt
$ctype      = $_SERVER['CONTENT_TYPE'] ?? '';
$ctypeBase  = strtolower(trim(explode(';', $ctype)[0]));

$stub = null;
$scrapekey = null;
$rawInput = null;   // für rohe POSTs
$jsonBody = null;   // für JSON-POSTs nach Entfernen der Keys
$url = null;

// aus Query
if (array_key_exists('stub', $qsParams))      { $stub = $qsParams['stub']; unset($qsParams['stub']); }
if (array_key_exists('scrapekey', $qsParams)) { $scrapekey = $qsParams['scrapekey']; unset($qsParams['scrapekey']); }

if ($method === 'POST') {
    if ($ctypeBase === 'application/json') {
        $rawInput = file_get_contents('php://input');
        $tmp = json_decode($rawInput ?: '', true);
        if (json_last_error() === JSON_ERROR_NONE && is_array($tmp)) {
            if ($stub === null && array_key_exists('stub', $tmp))          { $stub = $tmp['stub']; }
            if ($scrapekey === null && array_key_exists('scrapekey', $tmp)){ $scrapekey = $tmp['scrapekey']; }
            unset($tmp['stub'], $tmp['scrapekey']);
            $jsonBody = $tmp;
        } // unparsebares JSON: scrapekey/stub müssen in Query kommen
    } elseif ($ctypeBase === 'application/x-www-form-urlencoded' || $ctypeBase === 'multipart/form-data') {
        if ($stub === null && isset($postParams['stub']))          { $stub = $postParams['stub']; }
        if ($scrapekey === null && isset($postParams['scrapekey'])){ $scrapekey = $postParams['scrapekey']; }
        unset($postParams['stub'], $postParams['scrapekey']);
        if ($ctypeBase !== 'multipart/form-data') {
            // Rohdaten werden unten aus $postParams gebaut
        }
    } else {
        // andere Typen: Roh-Body durchreichen; Keys müssen aus Query/Form kommen
        $rawInput = file_get_contents('php://input');
    }
}

// --- scrapekey prüfen ---
if (!is_string($scrapekey) || $scrapekey === '') {
    http_response_code(403);
    echo 'forbidden';
    exit;
}
if (!hash_equals($EXPECTED_SCRAPEKEY, $scrapekey)) {
    http_response_code(403);
    echo 'forbidden';
    exit;
}

// --- stub validieren ---
if ($stub === null) {
    http_response_code(400);
    echo 'Missing required parameter: stub';
    exit;
}

$s = strtr($stub, '-_', '+/'); 
$s .= str_repeat('=', (4 - strlen($s) % 4) % 4);
$url = base64_decode($s, true);
if ($url === false) throw new InvalidArgumentException('Invalid base64url: ' . $stub);

if (!filter_var($url, FILTER_VALIDATE_URL)) {
    http_response_code(400);
    echo 'Invalid stub URL';
    exit;
}
$pu = parse_url($url);
if (!in_array(strtolower($pu['scheme'] ?? ''), ['http', 'https'], true)) {
    http_response_code(400);
    echo 'stub must use http or https scheme';
    exit;
}
$targetHost = $pu['host'] . (isset($pu['port']) ? ':' . $pu['port'] : '');


// --- Ziel-URL (stub-Query + eingehende Query ohne stub/scrapekey) ---
$auth = '';
if (isset($pu['user'])) {
    $auth = $pu['user'] . (isset($pu['pass']) ? ':' . $pu['pass'] : '') . '@';
}
$baseUrl =
    $pu['scheme'] . '://' .
    $auth .
    $pu['host'] .
    (isset($pu['port']) ? ':' . $pu['port'] : '') .
    ($pu['path'] ?? '');

$stubQuery = [];
if (!empty($pu['query'])) parse_str($pu['query'], $stubQuery);
$mergedQuery = array_merge($stubQuery, $qsParams);
$queryString = http_build_query($mergedQuery);
$targetUrl   = $baseUrl . ($queryString !== '' ? ('?' . $queryString) : '');

// --- eingehende Header übernehmen (ohne Host/CL/CT/Hop-by-hop) ---
$incomingHeaders = getallheaders();
$hopByHop = ['Connection','Proxy-Authenticate','Proxy-Authorization','TE','Trailer','Upgrade','Keep-Alive'];
$exclude  = array_merge($hopByHop, ['Host','Content-Length','Content-Type']); // Content-Length nie übernehmen
$outHeaders = [];
foreach ($incomingHeaders as $name => $value) {
    // Browser-/CF-/CORS-Header NICHT weiterreichen
    $lname = strtolower($name);
    if (in_array($name, $exclude, true)) continue;
    if ($lname === 'x-forwarded-for' || $lname === 'x-forwarded-host' || $lname === 'x-forwarded-proto') continue;
    if ($lname === 'accept-encoding') continue; // lassen wir cURL selbst setzen
    $outHeaders[] = $name . ': ' . $value;
}

$outHeaders[] = 'Host: ' . $targetHost;

// --- POST-Body vorbereiten ---
$postFields = null; // multipart
$postString = null; // json/urlencoded/raw

if ($method === 'POST') {
    if ($ctypeBase === 'application/json') {
        $postString = ($jsonBody !== null) ? json_encode($jsonBody, JSON_UNESCAPED_UNICODE) : ($rawInput ?? '');
        $outHeaders[] = 'Content-Type: application/json';
    } elseif ($ctypeBase === 'application/x-www-form-urlencoded') {
        $postString = http_build_query($postParams);
        $outHeaders[] = 'Content-Type: application/x-www-form-urlencoded';
    } elseif ($ctypeBase === 'multipart/form-data') {
        $postFields = $postParams; // stub/scrapekey entfernt
        // Dateien hinzufügen
        foreach ($_FILES as $field => $spec) {
            $normalize = function ($fieldBase, $s) use (&$postFields, &$normalize) {
                if (is_array($s['name'])) {
                    foreach ($s['name'] as $i => $name) {
                        $child = [
                            'name'     => $s['name'][$i],
                            'type'     => $s['type'][$i],
                            'tmp_name' => $s['tmp_name'][$i],
                            'error'    => $s['error'][$i],
                            'size'     => $s['size'][$i],
                        ];
                        $normalize($fieldBase . '[' . $i . ']', $child);
                    }
                } else {
                    if ((int)$s['error'] === UPLOAD_ERR_OK && is_uploaded_file($s['tmp_name'])) {
                        $postFields[$fieldBase] = new CURLFile($s['tmp_name'], $s['type'] ?: 'application/octet-stream', $s['name'] ?: 'blob');
                    }
                }
            };
            $normalize($field, $spec);
        }
        // Content-Type NICHT setzen → cURL erzeugt Boundary
    } else {
        $postString = $rawInput ?? '';
        if (!empty($ctype)) $outHeaders[] = 'Content-Type: ' . $ctype;
    }
}

// --- cURL-Aufruf ---
$ch = curl_init();
curl_setopt_array($ch, [
    CURLOPT_URL            => $targetUrl,
    CURLOPT_HTTPHEADER     => $outHeaders,
    CURLOPT_HEADER         => true,
    CURLOPT_RETURNTRANSFER => true,
    CURLOPT_FOLLOWLOCATION => false,
    CURLOPT_SSL_VERIFYPEER => true,
    CURLOPT_SSL_VERIFYHOST => 2,
    CURLOPT_TIMEOUT        => 60,
    CURLOPT_ENCODING       => '', // << erlaubt gzip/br automatisch
    CURLOPT_HTTP_VERSION   => CURL_HTTP_VERSION_2TLS, // << HTTP/2 bevorzugen
]);

if ($method === 'GET') {
    curl_setopt($ch, CURLOPT_HTTPGET, true);
} else {
    curl_setopt($ch, CURLOPT_POST, true);
    if ($postFields !== null) {
        curl_setopt($ch, CURLOPT_POSTFIELDS, $postFields); // multipart
    } else {
        curl_setopt($ch, CURLOPT_POSTFIELDS, $postString ?? '');
    }
}

$response = curl_exec($ch);
if ($response === false) {
    $err = curl_error($ch);
    curl_close($ch);
    http_response_code(502);
    echo 'Upstream error: ' . $err;
    exit;
}
$headerSize = curl_getinfo($ch, CURLINFO_HEADER_SIZE) ?: 0;
$httpCode   = curl_getinfo($ch, CURLINFO_HTTP_CODE) ?: 200;
curl_close($ch);

// --- Response zurückgeben ---
$rawHeaders = substr($response, 0, $headerSize);
$body       = substr($response, $headerSize);

// evtl. mehrere Header-Blöcke (1xx/Redirects)
$blocks = preg_split("/\r\n\r\n/", trim($rawHeaders));
$finalHeaderBlock = end($blocks) ?: '';
$lines = preg_split("/\r\n/", $finalHeaderBlock);
$statusLine = array_shift($lines);

// Statuscode setzen
if (preg_match('#^HTTP/\d\.\d\s+(\d{3})#', (string)$statusLine, $m)) {
    http_response_code((int)$m[1]);
} else {
    http_response_code($httpCode);
}

// Hop-by-hop-Header filtern, Rest durchreichen (inkl. Set-Cookie mehrfach)
$skip = [
  'connection','proxy-authenticate','proxy-authorization','te','trailer','upgrade','keep-alive',
  'content-encoding','content-length','transfer-encoding'
];
$inHeaders=print_r($incomingHeaders,true);
$outHeadersString=print_r($outHeaders,true);
$bodyText=print_r($jsonBody,true);
ini_set('error_log','/home/entsche1/public_html/entscheide/scraping_proxy/log/log.txt');
error_log("Hole {$url} ({$stub})");
error_log(" mit Daten\n{$bodyText}\nvom Request erhaltene Headers:\n{$inHeaders}\nund\ndann an den Server geschickte Headers:\n{$outHeadersString}\n und zurückerhaltenen Headers:\n{$rawHeaders}\n");
error_log("\nund zurückgegebene Headers:\n");
foreach ($lines as $h) {
    if (strpos($h, ':') === false) continue;
    [$name, $value] = explode(':', $h, 2);
    $name  = trim($name);
    $value = ltrim($value);
    if (in_array(strtolower($name), $skip, true)) continue;
    header($name . ': ' . $value, false);
    error_log("{$name}: {$value}\n");
}

echo $body;