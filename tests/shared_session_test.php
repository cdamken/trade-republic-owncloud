<?php
/**
 * One Trade Republic session for the TR apps, and the shared Python runtime:
 * `php tests/shared_session_test.php` (no ownCloud, no network).
 *
 * OCP is stubbed to the bare minimum and Python is replaced by a script that
 * records its argv and environment. The service is the real one.
 *   - pickRuntimeDir: the shared runtime (apps/tr_common/python) wins over the
 *     app's own; a venv without the `tr-trade` script does not count.
 *   - TR_TRADE_HOME: the tr_trade app's profile when it has a profile for this
 *     app's phone; this app's own profile dir otherwise; the config override
 *     beats both.
 *   - every Python launch is read-only (TR_READ_ONLY=1) and never carries the
 *     live-trading barrier.
 *   - lastJsonObject: reads the CLI's pretty-printed result from a job log.
 */

namespace OCP { interface IUserSession {} interface IConfig {} }
namespace OCP\Security { interface ICrypto {} }

namespace {
	class OC { public static $SERVERROOT = '/tmp'; }

	require_once __DIR__ . '/../lib/Service/BaseOwnCloudService.php';
	require_once __DIR__ . '/../lib/Service/TrService.php';

	use OCA\TradeRepublic\Service\TrService;

	class StubUser { public function getUID() { return 'alice'; } }
	class StubSession implements \OCP\IUserSession { public function getUser() { return new StubUser(); } }
	class StubCrypto implements \OCP\Security\ICrypto {
		public function decrypt($v) { return \substr((string) $v, 4); }
		public function encrypt($v) { return 'enc:' . $v; }
	}
	class StubConfig implements \OCP\IConfig {
		public array $sys; public array $user = [];
		public function __construct(array $sys) { $this->sys = $sys; }
		public function getSystemValue($k, $d = '') { return $this->sys[$k] ?? $d; }
		public function getUserValue($u, $app, $k, $d = '') { return $this->user[$u][$app][$k] ?? $d; }
		public function setUserValue($u, $app, $k, $v) { $this->user[$u][$app][$k] = $v; }
		public function deleteUserValue($u, $app, $k) { unset($this->user[$u][$app][$k]); }
	}

	$pass = 0; $fail = 0;
	function ok(bool $c, string $m): void { global $pass, $fail; if ($c) { $pass++; echo "ok   $m\n"; } else { $fail++; echo "FAIL $m\n"; } }
	function rrm(string $d): void {
		if (!\is_dir($d)) { return; }
		foreach (\scandir($d) ?: [] as $f) {
			if ($f === '.' || $f === '..') { continue; }
			$p = $d . '/' . $f;
			(\is_dir($p) && !\is_link($p)) ? rrm($p) : @\unlink($p);
		}
		@\rmdir($d);
	}
	function venv(string $dir, bool $withCli): void {
		@\mkdir($dir . '/.venv/bin', 0700, true);
		\file_put_contents($dir . '/.venv/bin/python', "#!/bin/sh\n"); \chmod($dir . '/.venv/bin/python', 0755);
		if ($withCli) { \file_put_contents($dir . '/.venv/bin/tr-trade', "#!/bin/sh\n"); \chmod($dir . '/.venv/bin/tr-trade', 0755); }
	}

	$tmp = \sys_get_temp_dir() . '/trro_shared_' . \getmypid();
	rrm($tmp); @\mkdir($tmp, 0700, true);
	$tmp = (string) \realpath($tmp);

	// ── pickRuntimeDir ─────────────────────────────────────────────────────────
	$apps = $tmp . '/apps';
	@\mkdir($apps . '/trade_republic/python', 0700, true);
	ok(TrService::pickRuntimeDir($apps . '/trade_republic') === null, 'runtime: nothing built -> null (falls back to python3)');
	venv($apps . '/trade_republic/python', false);
	ok(TrService::pickRuntimeDir($apps . '/trade_republic') === null, 'runtime: own venv WITHOUT the tr-trade script (the old tr-api venv) does not count');
	venv($apps . '/trade_republic/python', true);
	ok(TrService::pickRuntimeDir($apps . '/trade_republic') === $apps . '/trade_republic/python', 'runtime: own venv with the library is the fallback');
	venv($apps . '/tr_common/python', true);
	ok(TrService::pickRuntimeDir($apps . '/trade_republic') === $apps . '/tr_common/python', 'runtime: the shared apps/tr_common/python wins');
	\unlink($apps . '/tr_common/python/.venv/bin/tr-trade');
	ok(TrService::pickRuntimeDir($apps . '/trade_republic') === $apps . '/trade_republic/python', 'runtime: a shared venv without the library is skipped');

	// ── TR_TRADE_HOME and the env of the fetch ─────────────────────────────────
	$data = $tmp . '/data';
	$envLog = $tmp . '/env.log';
	$fakePy = $tmp . '/fakepython';
	\file_put_contents($fakePy, "#!/bin/sh\n{ echo \"ARGV:\$*\"; env | sort; } > '$envLog'\nexit 0\n");
	\chmod($fakePy, 0755);
	$phone = '+4900000000000';
	$config = new StubConfig(['datadirectory' => $data, 'trade_republic.python_bin' => $fakePy]);
	$config->setUserValue('alice', 'trade_republic', 'phone', $phone);
	$config->setUserValue('alice', 'trade_republic', 'pin_enc', 'enc:PINSECRET');
	$svc = new TrService(new StubSession(), $config, new StubCrypto());

	function fetchEnv(TrService $svc, string $envLog): array {
		@\unlink($envLog);
		$svc->runFetch(null);
		$out = ['ARGV' => ''];
		foreach ((array) @\file($envLog, FILE_IGNORE_NEW_LINES) as $l) {
			if (\strpos($l, 'ARGV:') === 0) { $out['ARGV'] = \substr($l, 5); continue; }
			$p = \explode('=', $l, 2);
			if (\count($p) === 2) { $out[$p[0]] = $p[1]; }
		}
		return $out;
	}

	$own = $data . '/alice/trade_republic/profile';
	$sib = $data . '/alice/tr_trade/profile';

	$e = fetchEnv($svc, $envLog);
	ok(($e['TR_TRADE_HOME'] ?? '') === $own . '/.tr-trade-api', 'no tr_trade profile: the session lives in this app\'s own profile dir');
	ok(($e['HOME'] ?? '') === $own && \strpos($e['ARGV'], '--profile-dir ' . $own . ' ') !== false, 'no tr_trade profile: HOME and --profile-dir are the own profile dir');

	@\mkdir($sib . '/.tr-trade-api/profiles/+4911111111111', 0700, true);
	$e = fetchEnv($svc, $envLog);
	ok(($e['TR_TRADE_HOME'] ?? '') === $own . '/.tr-trade-api', 'tr_trade profile for ANOTHER phone: not shared (never logs this phone into someone else\'s profile)');

	@\mkdir($sib . '/.tr-trade-api/profiles/' . $phone, 0700, true);
	$e = fetchEnv($svc, $envLog);
	ok(($e['TR_TRADE_HOME'] ?? '') === $sib . '/.tr-trade-api', 'tr_trade profile for the same phone: ONE session, TR_TRADE_HOME is the tr_trade app\'s');
	ok(($e['HOME'] ?? '') === $sib && \strpos($e['ARGV'], '--profile-dir ' . $sib . ' ') !== false, 'shared: HOME and --profile-dir are the dir that holds it');
	ok(\strpos($e['ARGV'], '--data-dir ' . $data . '/alice/trade_republic') !== false, 'shared: the app\'s DATA stays in its own folder (only the session moves)');
	ok(($e['TR_READ_ONLY'] ?? '') === '1' && !isset($e['TR_TRADE_LIVE']), 'shared: the fetch is read-only and never carries the live-trading barrier');
	ok(($e['TR_PHONE'] ?? '') === $phone && ($e['TR_PIN'] ?? '') === 'PINSECRET' && \strpos($e['ARGV'], $phone) === false && \strpos($e['ARGV'], 'PINSECRET') === false, 'credentials travel in the env, never on argv');
	ok(!\is_dir($sib . '/audit') && !\file_exists($sib . '/login_status.json'), 'shared: nothing of the tr_trade app (audit log, login status) is created or touched');

	$config->sys['trade_republic.tr_trade_home'] = $tmp . '/override-home';
	$e = fetchEnv($svc, $envLog);
	ok(($e['TR_TRADE_HOME'] ?? '') === $tmp . '/override-home' && ($e['HOME'] ?? '') === $tmp, 'config override trade_republic.tr_trade_home beats both');
	unset($config->sys['trade_republic.tr_trade_home']);

	// ── lastJsonObject ─────────────────────────────────────────────────────────
	$pretty = "Fetching documents...\n{\n  \"out_dir\": \"/x\",\n  \"counts\": {\n    \"trades\": 3,\n    \"dividends\": 1\n  },\n  \"manifest\": \"/x/manifest.json\"\n}\n";
	$r = TrService::lastJsonObject($pretty);
	ok(\is_array($r) && ($r['counts']['trades'] ?? null) === 3, 'docs log: reads the pretty-printed (indent=2) success result');
	$r = TrService::lastJsonObject("noise\n{\"error\": \"silent refresh failed (401)\", \"error_type\": \"RuntimeError\", \"code\": \"session_expired\"}\n");
	ok(\is_array($r) && ($r['code'] ?? '') === 'session_expired', 'docs log: reads the one-line error');
	$r = TrService::lastJsonObject($pretty . "a warning printed after the result\n");
	ok(\is_array($r) && isset($r['counts']), 'docs log: lines after the result do not hide it');
	$r = TrService::lastJsonObject("{\"error\": \"first\", \"code\": \"a\"}\n" . $pretty);
	ok(\is_array($r) && isset($r['counts']), 'docs log: the LAST object wins');
	ok(TrService::lastJsonObject("no json here\n}\n{ not json\n") === null && TrService::lastJsonObject('') === null, 'docs log: no object -> null');

	rrm($tmp);
	echo "\n$pass ok, $fail failed\n";
	exit($fail === 0 ? 0 : 1);
}
