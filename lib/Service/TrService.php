<?php
/**
 * Per-user bridge to the tr-api Python library.
 *
 * Every public method here operates on a single ownCloud user. The userId is
 * resolved lazily from IUserSession (see BaseOwnCloudService::userId()),
 * which makes leaking another user's data structurally impossible: every
 * path goes through userId() at request time, and there is no setter for it.
 *
 * Storage layout (datadirectory is the ownCloud root data dir):
 *
 *   {datadirectory}/{uid}/trade_republic/
 *     ├── profile/             ← tr-api profile dir (cookies, config). 0700.
 *     │   ├── cookies.json     ← session cookies; written by tr-api login flow
 *     │   └── profile.json
 *     ├── .pending_login.json  ← in-flight processId between push & code submit
 *     ├── portfolio.json       ← shaped portfolio for the dashboard
 *     ├── portfolio_raw.json   ← raw TR WS payload (debug)
 *     ├── account_transactions.csv  ← timelineTransactions in pytr CSV layout
 *     ├── analytics.json       ← cash flow / dividends / monthly aggregates
 *     ├── net_worth_history.json    ← daily snapshot rows
 *     ├── last_update.date     ← "YYYY-MM-DD"
 *     └── fetch.log            ← stdout/stderr of the last wrapper run
 *
 * Credentials live in IConfig (user prefs); PIN is encrypted with ICrypto.
 *
 * Site admins control the Python interpreter via system config:
 *
 *     occ config:system:set trade_republic.python_bin --value=/path/to/venv/bin/python
 *
 * The venv must have tr-api installed (`pip install tr-api[browser]`).
 *
 * Shared DI plumbing (constructor, userId, userDir, runProcess, EXIT_*)
 * lives in BaseOwnCloudService — see that file for the security boundary
 * + subprocess gotchas. This class only carries TR-specific logic.
 */

namespace OCA\TradeRepublic\Service;

class TrService extends BaseOwnCloudService {

	const APPID = 'trade_republic';

	protected function appDirName(): string {
		return 'trade_republic';
	}

	// ------------------------------------------------------------------
	// Paths (per-user, isolated)
	// ------------------------------------------------------------------
	/**
	 * Where PDF documents land. We write INTO the user's Files area so
	 * documents show up automatically in the ownCloud Files app — no
	 * separate download / browse step needed. The subfolder is per-user
	 * configurable via `getDocsFolder()`; default `Trade_Republic_Docs`.
	 */
	public function userDocsDir(): string {
		$path = $this->userFilesRoot() . '/' . $this->getDocsFolder();
		if (!is_dir($path)) {
			// 0755 to match the user's other Files folders — 0750 left the
			// folder unreadable to group/other and was inconsistent with the
			// rest of the user's tree (the web server owns it as www-data, so
			// it could still serve it, but we keep perms uniform).
			@mkdir($path, 0755, true);
		}
		return $path;
	}

	/**
	 * Absolute path to the user's Files root, e.g.
	 * `{datadir}/<uid>/files`. This is what ownCloud's WebDAV/file picker
	 * uses as the user's virtual root.
	 */
	private function userFilesRoot(): string {
		return $this->dataDirRoot . '/' . $this->userId() . '/files';
	}

	/**
	 * The user-chosen subfolder inside their Files root where TR PDFs
	 * are written. Stored in `oc_preferences` (key `docs_folder`).
	 * Returned as a path RELATIVE to the Files root, with no leading or
	 * trailing slash. Defaults to `Trade_Republic_Docs`.
	 */
	public function getDocsFolder(): string {
		$raw = (string) $this->config->getUserValue(
			$this->userId(), self::APPID, 'docs_folder', 'Trade_Republic_Docs'
		);
		$normalised = $this->normaliseDocsFolder($raw);
		// Fall back rather than throwing — bad stored value shouldn't brick
		// the dashboard. Caller (setter) is where validation should live.
		return $normalised === '' ? 'Trade_Republic_Docs' : $normalised;
	}

	/**
	 * Persist a new docs folder for the current user. Path is treated as
	 * relative to the user's Files root: leading/trailing slashes are
	 * stripped, segments are validated, and `..` is rejected. Empty input
	 * is rejected too — pass `Trade_Republic_Docs` to restore the default.
	 *
	 * @throws \InvalidArgumentException on empty or unsafe input
	 */
	public function setDocsFolder(string $path): void {
		$normalised = $this->normaliseDocsFolder($path);
		if ($normalised === '') {
			throw new \InvalidArgumentException('folder must not be empty');
		}
		$this->config->setUserValue(
			$this->userId(), self::APPID, 'docs_folder', $normalised
		);
	}

	private function normaliseDocsFolder(string $path): string {
		$path = trim($path);
		// Collapse Windows-style separators just in case the picker hands
		// us one, then strip surrounding slashes.
		$path = str_replace('\\', '/', $path);
		$path = trim($path, '/');
		if ($path === '') {
			return '';
		}
		$segments = [];
		foreach (explode('/', $path) as $seg) {
			$seg = trim($seg);
			if ($seg === '' || $seg === '.') {
				continue;
			}
			if ($seg === '..') {
				throw new \InvalidArgumentException('folder must not contain ".." segments');
			}
			// Block NUL and control bytes; the rest of the cleanup is up
			// to the filesystem.
			if (preg_match('/[\x00-\x1f]/', $seg)) {
				throw new \InvalidArgumentException('folder contains invalid characters');
			}
			$segments[] = $seg;
		}
		return implode('/', $segments);
	}

	public function profileDir(): string {
		$path = $this->userDir() . '/profile';
		if (!is_dir($path)) {
			@mkdir($path, 0700, true);
		}
		return $path;
	}

	public function dataPath(string $name): string {
		// Whitelist to avoid path traversal via the api#data route.
		$allowed = [
			'portfolio.json',
			'analytics.json',
			'net_worth_history.json',
			'last_update.date',
			// Raw CSV consumed by Orders + Ledger pages (2026-06-02 port).
			'account_transactions.csv',
			// Savings plans (Savings page).
			'savings_plans.json',
		];
		if (!in_array($name, $allowed, true)) {
			throw new \InvalidArgumentException("unknown data file: $name");
		}
		return $this->userDir() . '/' . $name;
	}

	// ------------------------------------------------------------------
	// Credentials (per-user, PIN encrypted)
	// ------------------------------------------------------------------
	/**
	 * The logged-in user's id, exposed for controllers that need to pass it
	 * to the DB-backed services (IngestService / AnalysisService). Resolves
	 * from IUserSession via the base class — never from request input.
	 */
	public function currentUserId(): string {
		return $this->userId();
	}

	public function getPhone(): string {
		return (string) $this->config->getUserValue($this->userId(), self::APPID, 'phone', '');
	}

	public function isConfigured(): bool {
		$phone = $this->getPhone();
		$pin = (string) $this->config->getUserValue($this->userId(), self::APPID, 'pin_enc', '');
		return $phone !== '' && $phone[0] === '+' && $pin !== '';
	}

	public function setCredentials(string $phone, string $pin): array {
		// A running fetch reads the decrypted PIN and writes into userDir;
		// overwriting credentials mid-fetch races it. Guard with the same lock.
		$lock = $this->acquireUpdateLock();
		if ($lock === null) {
			return ['status' => 'busy'];
		}
		if ($lock === false) {
			$this->logError('update lock unavailable; saving credentials without concurrency guard');
		}
		try {
			$oldPhone = $this->getPhone();
			$this->config->setUserValue($this->userId(), self::APPID, 'phone', $phone);
			$this->config->setUserValue(
				$this->userId(), self::APPID, 'pin_enc',
				$this->crypto->encrypt($pin)
			);
			// Different phone number for the SAME TR account (the real case: a
			// new SIM/number, not a new account). Keep ALL data + DB history;
			// just drop the pending-login tied to the old number so the next
			// Update starts a clean push-approval with the new one. A genuinely
			// different TR account should use Reset (the Settings note says so) —
			// we never auto-wipe irreversible history on a credential save. A
			// PIN-only change ($oldPhone === $phone) touches nothing.
			if ($oldPhone !== '' && $oldPhone !== $phone) {
				@unlink($this->userDir() . '/.pending_login.json');
			}
			return ['status' => 'ok'];
		} finally {
			$this->releaseUpdateLock($lock);
		}
	}

	private function getDecryptedPin(): string {
		$enc = (string) $this->config->getUserValue($this->userId(), self::APPID, 'pin_enc', '');
		if ($enc === '') {
			return '';
		}
		try {
			return $this->crypto->decrypt($enc);
		} catch (\Exception $e) {
			return '';
		}
	}

	// ------------------------------------------------------------------
	// Reset (wipe everything for this user)
	// ------------------------------------------------------------------
	public function reset(?callable $withinLock = null): array {
		// Logout/wipe must not race an in-flight fetch: deleting files the
		// wrapper is still rewriting corrupts the run. Take the same lock.
		$lock = $this->acquireUpdateLock();
		if ($lock === null) {
			return ['status' => 'busy'];
		}
		if ($lock === false) {
			$this->logError('update lock unavailable; resetting without concurrency guard');
		}
		try {
			// The documents download runs as a DETACHED job (setsid nohup) that
			// does NOT hold this lock and lives for minutes. Wiping the profile
			// + status files out from under a live job would leave it downloading
			// into a just-deleted account and rewriting its .rc into a clean dir.
			// Don't kill it; refuse the reset until it finishes.
			if (($this->docsStatus()['state'] ?? 'idle') === 'running') {
				return [
					'status' => 'busy',
					'detail' => 'A document download is running. Wait for it to finish, then try again.',
				];
			}
			$this->config->deleteUserValue($this->userId(), self::APPID, 'phone');
			$this->config->deleteUserValue($this->userId(), self::APPID, 'pin_enc');
			$this->config->deleteUserValue($this->userId(), self::APPID, 'docs_folder');
			// Keep the data dir AND the update.lock we hold (see
			// clearUserDirExceptLock for the NFS/lock-inode reasons); wipe the rest.
			$this->clearUserDirExceptLock();
			// Run the DB purge (if any) WHILE STILL HOLDING THE LOCK, so it
			// cannot race a previous Update's ingest. A failure here propagates
			// (the controller turns it into a 500): a partial reset must surface.
			if ($withinLock !== null) {
				$withinLock();
			}
			return ['status' => 'ok'];
		} finally {
			$this->releaseUpdateLock($lock);
		}
	}

	private function rrmdir(string $dir): void {
		if (!is_dir($dir)) {
			return;
		}
		$items = scandir($dir);
		if ($items === false) {
			return;
		}
		foreach ($items as $item) {
			if ($item === '.' || $item === '..') {
				continue;
			}
			$path = $dir . '/' . $item;
			if (is_dir($path) && !is_link($path)) {
				$this->rrmdir($path);
			} else {
				@unlink($path);
			}
		}
		@rmdir($dir);
	}

	// ------------------------------------------------------------------
	// Per-user update lock. A fetch runs up to 300s; saving credentials,
	// logging out or clearing data mid-fetch would race the wrapper's writes
	// (and a reset would delete files it is still rewriting). Every mutating
	// path takes this same advisory flock on {userDir}/update.lock.
	//
	// acquireUpdateLock() returns: a resource when acquired, null when another
	// process holds it (caller reports BUSY), or false when the lockfile can't
	// be opened at all (caller proceeds WITHOUT a guard, logging it — better to
	// run unguarded than to hard-fail every update on a broken lockfile).
	// ------------------------------------------------------------------
	private function acquireUpdateLock() {
		$lock = @fopen($this->userDir() . '/update.lock', 'c');
		if ($lock === false) {
			return false;
		}
		if (!flock($lock, LOCK_EX | LOCK_NB)) {
			fclose($lock);
			return null;
		}
		return $lock;
	}

	private function releaseUpdateLock($lock): void {
		if (is_resource($lock)) {
			flock($lock, LOCK_UN);
			fclose($lock);
		}
	}

	/** Remove everything under userDir EXCEPT the directory itself and the
	 *  update.lock file we are holding. On NFS, deleting the open lock turns it
	 *  into .nfsXXXX (so rmdir fails "Directory not empty") AND a fresh lock of
	 *  a different inode would stop excluding a still-running fetch. Keep the
	 *  dir + lockfile; everything else (incl. benchmark_cache/) goes. */
	private function clearUserDirExceptLock(): void {
		$dir = $this->userDir();
		$items = scandir($dir);
		if ($items === false) {
			return;
		}
		foreach ($items as $item) {
			if ($item === '.' || $item === '..' || $item === 'update.lock') {
				continue;
			}
			$path = $dir . '/' . $item;
			if (is_dir($path) && !is_link($path)) {
				$this->rrmdir($path);
			} else {
				@unlink($path);
			}
		}
	}

	// ------------------------------------------------------------------
	// Update: invoke the Python wrapper
	// ------------------------------------------------------------------
	/**
	 * Which python runs the tr-api wrapper. Self-contained by default:
	 * the venv lives inside the app folder (python/.venv/bin/python), built
	 * by python/bootstrap.sh, so the app carries its own runtime and
	 * migrates by copy-folder + bootstrap. Resolution order:
	 *   1. config:system 'trade_republic.python_bin' if set (override /
	 *      rollback; e.g. a legacy /opt venv).
	 *   2. the app-folder venv python/.venv/bin/python if present.
	 *   3. bare 'python3' from PATH (last resort).
	 * realpath() is applied to the venv bin DIR, not the python entry: that
	 * entry is a symlink to the base interpreter, and resolving it would drop
	 * the venv's site-packages.
	 */
	private function pythonBin(): string {
		$override = (string) $this->config->getSystemValue('trade_republic.python_bin', '');
		if ($override !== '') {
			return $override;
		}
		$runtime = self::pickRuntimeDir(realpath(__DIR__ . '/../..') ?: (__DIR__ . '/../..'));
		if ($runtime !== null) {
			return $runtime . '/.venv/bin/python';
		}
		return 'python3';
	}

	/**
	 * The Python runtime this app runs on: the one SHARED by the Trade Republic
	 * apps, `apps/tr_common/python` (next to this app; written only by the
	 * tr_trade deploy), or this app's own `python/` as a way back. A runtime
	 * counts only if its venv carries the `tr-trade` console script, i.e. the
	 * tr-trade-api library is installed in it. Same rule as the tr_trade app
	 * (TradeService::pickRuntimeDir), so both always resolve the same venv.
	 * @return string|null absolute dir that holds .venv, or null if none is usable
	 */
	public static function pickRuntimeDir(string $appDir): ?string {
		foreach ([\dirname($appDir) . '/tr_common/python', $appDir . '/python'] as $dir) {
			// realpath on the bin DIR, not on the python entry: that entry is a
			// symlink to the base interpreter and resolving it drops the venv.
			$bin = realpath($dir . '/.venv/bin');
			if ($bin !== false && is_executable($bin . '/tr-trade') && is_executable($bin . '/python')) {
				return \dirname($bin, 2);
			}
		}
		return null;
	}

	/**
	 * Where Playwright keeps its Chromium build. Self-contained by default:
	 * the app-folder python/.playwright/, populated by python/bootstrap.sh
	 * (`playwright install chromium`), so Chromium migrates with the app
	 * folder (rebuilt per host, never copied). Resolution order:
	 *   1. config:system 'trade_republic.playwright_browsers_path' if set.
	 *   2. the app-folder python/.playwright if present.
	 *   3. the legacy shared cache '/var/cache/tr-playwright'.
	 */
	private function playwrightBrowsersPath(): string {
		$override = (string) $this->config->getSystemValue('trade_republic.playwright_browsers_path', '');
		if ($override !== '') {
			return $override;
		}
		$runtime = self::pickRuntimeDir(realpath(__DIR__ . '/../..') ?: (__DIR__ . '/../..'));
		if ($runtime !== null) {
			// tr_common keeps Chromium in .pw-browsers; this app's own runtime used .playwright.
			foreach (['/.pw-browsers', '/.playwright'] as $sub) {
				if (is_dir($runtime . $sub)) {
					return $runtime . $sub;
				}
			}
		}
		return '/var/cache/tr-playwright';
	}

	/**
	 * The dir tr-trade-api uses for this user's profile (cookies, device id,
	 * session lock). Callers export it as TR_TRADE_HOME.
	 *
	 * ONE Trade Republic session for the TR apps: when this user has a profile
	 * in the tr_trade app for the same phone, that profile is used. One login
	 * (from either app) then serves both, and both refresh the same cookie jar
	 * under the library's per-profile lock. A user without the tr_trade app
	 * keeps a session of their own inside this app's profile dir.
	 * `trade_republic.tr_trade_home` overrides both (tests, rollback).
	 */
	private function trTradeHome(): string {
		$override = (string) $this->config->getSystemValue('trade_republic.tr_trade_home', '');
		if ($override !== '') {
			return $override;
		}
		$shared = $this->sharedTrTradeHome();
		return $shared !== null ? $shared : $this->profileDir() . '/.tr-trade-api';
	}

	/** The tr_trade app's profile home for this user, if it holds a profile for this app's phone. */
	private function sharedTrTradeHome(): ?string {
		$phone = $this->getPhone();
		if ($phone === '') {
			return null;
		}
		$home = \dirname($this->userDir()) . '/tr_trade/profile/.tr-trade-api';
		return is_dir($home . '/profiles/' . $phone) ? $home : null;
	}

	/** HOME for the Python processes: the dir that holds TR_TRADE_HOME (writable, never /var/www). */
	private function trHome(): string {
		return \dirname($this->trTradeHome());
	}

	/**
	 * One-time, non-destructive cookie migration from the old tr-api profile
	 * (`<profile>/.tr-api`) to the tr-trade-api layout, so users are not forced
	 * to re-login when the app moves onto tr-trade-api. Identical on-disk layout
	 * (`active` + `profiles/<phone>/{meta.json,device_id,cookies.txt}`), so a
	 * verbatim copy. Runs only in stage 1 (TR_TRADE_HOME inside this user's own
	 * profile dir); no-op in stage 2. Leaves `.tr-api` as a rollback. Deploy
	 * note: tr_trade's Profile must accept tr-api's meta.json; verify on the
	 * first live run (worst case: one re-login).
	 */
	private function migrateLegacyProfile(): void {
		$dst = $this->trTradeHome();
		$profile = $this->profileDir();
		if (strpos($dst, $profile) !== 0) {
			return; // stage 2 target lives elsewhere -> never copy
		}
		if (is_dir($dst)) {
			return; // already migrated, or a fresh tr-trade-api session exists
		}
		$src = $profile . '/.tr-api';
		if (!is_dir($src)) {
			return; // new user -> normal login flow
		}
		$this->copyTree($src, $dst);
	}

	/** Recursive copy, best-effort, preserving file modes. */
	private function copyTree(string $src, string $dst): void {
		@mkdir($dst, 0700, true);
		foreach ((@scandir($src) ?: []) as $item) {
			if ($item === '.' || $item === '..') { continue; }
			$sp = $src . '/' . $item;
			$dp = $dst . '/' . $item;
			if (is_dir($sp)) {
				$this->copyTree($sp, $dp);
			} else {
				@copy($sp, $dp);
				$perm = @fileperms($sp);
				if ($perm !== false) { @chmod($dp, $perm & 0777); }
			}
		}
	}

	/**
	 * Runs the bridge script and returns ['exitCode' => int, 'stdout' => str, 'stderr' => str].
	 *
	 * Two-step login: the first call (with $mfaCode === null) initiates the
	 * push and exits 10 (mfa_required) so the browser opens its 4-digit modal.
	 * The second call passes the code via $mfaCode and completes the login.
	 *
	 * $full forces a full transactions re-download (the wrapper does
	 * incremental by default).
	 */
	public function runFetch(?string $mfaCode, bool $full = false, bool $approveLogin = false, ?callable $onSuccess = null): array {
		if (!$this->isConfigured()) {
			return ['exitCode' => self::EXIT_CONFIG_ERROR, 'stdout' => '', 'stderr' => 'credentials not configured'];
		}

		$python = $this->pythonBin();
		$script = realpath(__DIR__ . '/../../python/fetch_wrapper.py');
		if ($script === false || !is_file($script)) {
			return ['exitCode' => self::EXIT_CONFIG_ERROR, 'stdout' => '', 'stderr' => 'fetch_wrapper.py not found'];
		}

		$cmd = [
			$python,
			$script,
			'--profile-dir', $this->trHome(),
			'--data-dir',    $this->userDir(),
		];
		if ($mfaCode !== null) {
			$cmd[] = '--mfa-code';
			$cmd[] = $mfaCode;
		}
		if ($full) {
			$cmd[] = '--full';
		}
		if ($approveLogin) {
			$cmd[] = '--approve-login';
		}

		$env = [
			'TR_PHONE'    => $this->getPhone(),
			'TR_PIN'      => $this->getDecryptedPin(),
			'PATH'        => getenv('PATH') ?: '/usr/local/bin:/usr/bin:/bin',
			'HOME'        => $this->trHome(),
			'LANG'        => 'C.UTF-8',
			// tr-trade-api: this user's profile dir + read-only (no order writes).
			'TR_TRADE_HOME' => $this->trTradeHome(),
			'TR_READ_ONLY'  => '1',
		];
		// Shared Playwright/Chromium cache. The wrapper re-points HOME to a
		// per-user profile dir, which would otherwise force Playwright to
		// re-download Chromium on every first run. Default matches INSTALL.md;
		// override with `occ config:system:set trade_republic.playwright_browsers_path`.
		$browsersPath = $this->playwrightBrowsersPath();
		if ($browsersPath !== '') {
			$env['PLAYWRIGHT_BROWSERS_PATH'] = $browsersPath;
		}

		$this->migrateLegacyProfile();

		// One fetch per user at a time. A second "Update Now" while the first
		// is still running (up to 300s) would double-login and interleave
		// writes into the same data dir. Hold the per-user lock for the whole
		// subprocess; a concurrent caller gets EXIT_BUSY (→ 409) and retries.
		$lock = $this->acquireUpdateLock();
		if ($lock === null) {
			return ['exitCode' => self::EXIT_BUSY, 'stdout' => '', 'stderr' => 'an update is already running for this account'];
		}
		if ($lock === false) {
			$this->logError('update lock unavailable; running fetch without concurrency guard');
		}
		try {
			// 300s: a first login now blocks up to ~90s waiting for the user to
			// approve the push in the TR app (v2 push-approval), then the fetch
			// itself runs. 240s was occasionally too tight with the approval wait.
			$result = $this->runProcess($cmd, $env, 300);
			// Run the DB ingest (if any) WHILE STILL HOLDING THE LOCK, so a
			// concurrent Reset/purge can't delete rows this ingest is still
			// inserting. The ingest is slow (thousands of upserts); doing it
			// outside the lock reopened the very race the lock exists to close.
			// The callback owns its own error handling — a DB hiccup must not
			// fail the fetch.
			if (($result['exitCode'] ?? -1) === self::EXIT_OK && $onSuccess !== null) {
				$onSuccess();
			}
			return $result;
		} finally {
			$this->releaseUpdateLock($lock);
		}
	}

	// ------------------------------------------------------------------
	// Documents: bulk PDF download via `tr-api docs download`
	// ------------------------------------------------------------------
	//
	// The download is a BACKGROUND JOB, not a synchronous request. A full
	// history is thousands of PDFs and can take 10-30 min — far longer than
	// any browser/proxy will hold an HTTP request open. The old synchronous
	// version made the fetch time out client-side ("Failed to fetch") while
	// the subprocess kept running server-side, which also let the UI re-enable
	// the Documents button and trigger a second overlapping download.
	//
	// New model:
	//   startDocsDownload() → fast pre-auth check, then launch a DETACHED
	//       process (survives this request) and write a status file. Returns
	//       immediately with state=started|already_running|auth_required.
	//   docsStatus()        → polled by the browser; reads the status file,
	//       reconciles it when the detached job has finished (parses the CLI
	//       envelope from the job log), and reports running|done|error.
	//
	// Control files live in userDir() (the app data dir, NOT the synced Files
	// area): .docs_status.json, docs_download.log, .docs_download.rc.

	private function docsStatusPath(): string { return $this->userDir() . '/.docs_status.json'; }
	private function docsLogPath(): string    { return $this->userDir() . '/docs_download.log'; }
	private function docsRcPath(): string     { return $this->userDir() . '/.docs_download.rc'; }

	/** Max wall-clock we let a docs job run before we treat a missing rc as stale. */
	const DOCS_JOB_MAX_SECONDS = 7200; // 2h

	/**
	 * Launch a bulk PDF download in the background and return its initial state.
	 *
	 * Returns one of:
	 *   ['state' => 'started']
	 *   ['state' => 'already_running']
	 *   ['state' => 'auth_required', 'message' => ...]
	 *   ['state' => 'error', 'message' => ...]
	 *
	 * Optional $since (YYYY-MM-DD) and $kinds (csv) tighten the run.
	 */
	public function startDocsDownload(?string $since = null, ?string $kinds = null): array {
		if (!$this->isConfigured()) {
			return ['state' => 'error', 'message' => 'credentials not configured'];
		}

		// Don't launch a second job on top of a live one (the whole point of
		// disabling the button). Reconcile first so a finished-but-unreaped job
		// doesn't look "running" forever.
		$status = $this->docsStatus();
		if (($status['state'] ?? '') === 'running') {
			return ['state' => 'already_running'];
		}

		$python = $this->pythonBin();

		// Pre-auth check (synchronous, fast): ping, and if dead try the silent
		// pytr-style refresh. Bail with auth_required BEFORE launching so the UI
		// can prompt a full re-login instead of a job that dies instantly.
		//
		// This runs UNDER the update lock: `auth refresh` rewrites the profile's
		// session tokens, and a concurrent Update Now (runFetch) logging into the
		// same profile dir would race those writes and corrupt the session. We
		// hold the flock ONLY around this synchronous pre-auth — the detached
		// download job below lives for minutes and must not hold it (that would
		// block every Update Now for the whole download).
		$this->migrateLegacyProfile();
		$pingEnv = [
			'PATH' => getenv('PATH') ?: '/usr/local/bin:/usr/bin:/bin',
			'HOME' => $this->trHome(),
			'LANG' => 'C.UTF-8',
			'TR_TRADE_HOME' => $this->trTradeHome(),
			'TR_READ_ONLY'  => '1',
		];
		// `auth refresh` needs a WAF token, i.e. Playwright/Chromium. Chromium
		// lives in the app folder (python/.playwright), not in the default
		// ~/.cache/ms-playwright, so without this the refresh fails with
		// "Executable doesn't exist" and every docs run ends in auth_required.
		// Same variable runFetch() sets.
		$browsersPath = $this->playwrightBrowsersPath();
		if ($browsersPath !== '') {
			$pingEnv['PLAYWRIGHT_BROWSERS_PATH'] = $browsersPath;
		}
		$lock = $this->acquireUpdateLock();
		if ($lock === null) {
			return [
				'state'   => 'busy',
				'message' => 'An update is running. Wait for it to finish, then try Documents again.',
			];
		}
		if ($lock === false) {
			$this->logError('update lock unavailable; docs pre-auth running without concurrency guard');
		}
		try {
			$ping = $this->runProcess(
				[$python, '-m', 'tr_trade.cli', 'ping', '--phone', $this->getPhone()],
				$pingEnv, 20
			);
			// tr-trade-api CLI: stdout is the plain result ({"phone","alive":bool});
			// errors go to stderr with exit 1. alive:false is a normal answer.
			$pingResult = json_decode((string) $ping['stdout'], true);
			$alive = is_array($pingResult) && !empty($pingResult['alive']);
			if (!$alive) {
				$refresh = $this->runProcess(
					[$python, '-m', 'tr_trade.cli', 'refresh', '--phone', $this->getPhone()],
					$pingEnv, 45
				);
				// Success: exit 0 + stdout {"status":"refreshed",...}. A failed silent
				// refresh exits 1 (code session_expired), error on stderr, so stdout
				// carries no "refreshed" status.
				$refreshResult = json_decode((string) $refresh['stdout'], true);
				$refreshed = is_array($refreshResult)
				          && ($refreshResult['status'] ?? '') === 'refreshed';
				if (!$refreshed) {
					return [
						'state'   => 'auth_required',
						'message' => 'Your Trade Republic session expired and the silent refresh failed. Click Update Now to re-login (approve the login in your Trade Republic app), then try Documents again.',
					];
				}
			}
		} finally {
			// Release BEFORE launching the detached job so Update Now isn't
			// blocked for the whole (minutes-long) download.
			$this->releaseUpdateLock($lock);
		}

		// Write directly into the user's Files area so the PDFs show up in the
		// Files app without extra steps.
		$outDir = $this->userDocsDir();

		$cmd = [
			$python, '-m', 'tr_trade.cli',
			'docs-download',
			'--out', $outDir,
			'--phone', $this->getPhone(),
		];
		if ($since) { $cmd[] = '--since'; $cmd[] = $since; }
		if ($kinds) { $cmd[] = '--kinds'; $cmd[] = $kinds; }

		// Same HOME-redirect trick as runFetch(): make tr-api's
		// ~/.tr-api/profiles/<phone>/ land inside the per-user profile dir.
		$env = [
			'PATH' => getenv('PATH') ?: '/usr/local/bin:/usr/bin:/bin',
			'HOME' => $this->trHome(),
			'LANG' => 'C.UTF-8',
			'TR_TRADE_HOME' => $this->trTradeHome(),
			'TR_READ_ONLY'  => '1',
		];
		// The detached job may need a fresh WAF token too (see pre-auth above).
		if ($browsersPath !== '') {
			$env['PLAYWRIGHT_BROWSERS_PATH'] = $browsersPath;
		}

		if (!$this->launchDocsJob($cmd, $env)) {
			return ['state' => 'error', 'message' => 'Could not launch the download process.'];
		}

		$this->writeDocsStatus([
			'state'       => 'running',
			'started_at'  => date('c'),
			'finished_at' => null,
			'counts'      => null,
			'message'     => '',
			'since'       => $since,
			'kinds'       => $kinds,
		]);
		return ['state' => 'started'];
	}

	/**
	 * Fork the CLI as a fully detached process that outlives this request.
	 *
	 * The inner shell runs the command (stdout+stderr → job log), then writes
	 * its exit code to the rc file — that file's appearance is how docsStatus()
	 * knows the job finished. `setsid` puts the job in its own session so it
	 * fully detaches from the PHP-FPM worker (immune to the worker being
	 * recycled mid-download); `nohup` + redirecting every fd to /dev/null and
	 * backgrounding with `&` means proc_open returns immediately. proc_open is
	 * used (not exec) to stay consistent with runProcess and not depend on
	 * exec() being enabled.
	 */
	private function launchDocsJob(array $cmd, array $env): bool {
		$logFile = $this->docsLogPath();
		$rcFile  = $this->docsRcPath();
		@unlink($rcFile);
		@unlink($logFile);

		$envPrefix = '';
		foreach ($env as $k => $v) {
			$envPrefix .= $k . '=' . escapeshellarg((string) $v) . ' ';
		}
		$cmdStr = implode(' ', array_map('escapeshellarg', $cmd));
		$inner  = $envPrefix . $cmdStr
		        . ' > ' . escapeshellarg($logFile) . ' 2>&1; '
		        . 'echo $? > ' . escapeshellarg($rcFile);
		$line = 'setsid nohup sh -c ' . escapeshellarg($inner)
		      . ' < /dev/null > /dev/null 2>&1 &';

		$this->logInfo('startDocsDownload: launching detached docs job');
		$descriptorSpec = [
			0 => ['pipe', 'r'],
			1 => ['file', '/dev/null', 'w'],
			2 => ['file', '/dev/null', 'w'],
		];
		$proc = @proc_open($line, $descriptorSpec, $pipes, null, null);
		if (!is_resource($proc)) {
			$this->logError('startDocsDownload: proc_open failed to launch docs job');
			return false;
		}
		if (isset($pipes[0]) && is_resource($pipes[0])) {
			fclose($pipes[0]);
		}
		// The outer `sh` returns immediately (job backgrounded with &), so this
		// does NOT block on the download.
		proc_close($proc);
		return true;
	}

	/**
	 * Current state of the docs download for this user.
	 *
	 * Shape: ['state' => 'idle'|'running'|'done'|'error',
	 *         'counts' => array|null, 'message' => string,
	 *         'started_at' => string|null, 'finished_at' => string|null].
	 *
	 * When a running job's rc file has appeared (it finished), this reconciles
	 * the status once: parses the CLI envelope from the job log, records the
	 * counts, flips state to done/error, and kicks an files:scan so the new
	 * PDFs surface in the Files app.
	 */
	public function docsStatus(): array {
		$status = $this->readDocsStatus();
		if (($status['state'] ?? 'idle') !== 'running') {
			return $status;
		}

		$rcFile = $this->docsRcPath();
		if (is_file($rcFile)) {
			return $this->reconcileFinishedDocsJob($status, (string) @file_get_contents($rcFile));
		}

		// Still running — but guard against an orphaned status (worker killed
		// before writing rc): if it's been "running" longer than the ceiling,
		// call it stale so the button doesn't stay disabled forever.
		$startedAt = strtotime((string) ($status['started_at'] ?? '')) ?: 0;
		if ($startedAt > 0 && (time() - $startedAt) > self::DOCS_JOB_MAX_SECONDS) {
			$status['state']       = 'error';
			$status['finished_at'] = date('c');
			$status['message']     = 'The download did not finish within the time limit. Please try again.';
			$this->writeDocsStatus($status);
			return $status;
		}
		return $status;
	}

	/**
	 * The last JSON object in a job log. The CLI prints a successful result
	 * PRETTY-PRINTED (indent=2, many lines) and an error as one line, and the
	 * log may carry other lines before and after. So: take every line that
	 * starts an object at column 0, last one first, and decode from there to
	 * the last closing brace at column 0.
	 * @return array<string,mixed>|null
	 */
	public static function lastJsonObject(string $log): ?array {
		$lines = preg_split('/\r?\n/', $log) ?: [];
		$n = count($lines);
		for ($i = $n - 1; $i >= 0; $i--) {
			if (($lines[$i][0] ?? '') !== '{') { continue; }
			for ($j = $n - 1; $j >= $i; $j--) {
				$end = rtrim($lines[$j]);
				if ($end === '' || substr($end, -1) !== '}') { continue; }
				if ($j > $i && $end !== '}') { continue; }
				$decoded = json_decode(implode("\n", array_slice($lines, $i, $j - $i + 1)), true);
				if (is_array($decoded)) {
					return $decoded;
				}
			}
		}
		return null;
	}

	/** Parse the finished job's log + rc, persist a terminal status, scan files. */
	private function reconcileFinishedDocsJob(array $status, string $rcRaw): array {
		$rc = (int) trim($rcRaw);
		$log = (string) @file_get_contents($this->docsLogPath());

		// tr-trade-api CLI: the last well-formed JSON object in the log is the
		// plain result ({out_dir, counts, manifest}) on success, or {error,
		// error_type, code} on failure (exit != 0). The job log captures
		// stdout+stderr, so it is searched from the end either way.
		$result = self::lastJsonObject($log);

		$status['finished_at'] = date('c');
		if ($rc === 0 && is_array($result) && array_key_exists('counts', $result)) {
			$status['state']  = 'done';
			$status['counts'] = $result['counts'] ?? new \stdClass();
			$status['message'] = '';
			$this->writeDocsStatus($status);
			$this->scanDocsFolder(); // surface the new PDFs in the Files app
			return $status;
		}

		// Failure: surface the tr-trade-api error message where we have it.
		$exitCode = $rc;
		$msg = is_array($result) ? (string) ($result['error'] ?? '') : '';
		if ($msg === '') {
			$msg = $this->lastLine($log) ?: ('Download failed (exit ' . $exitCode . ').');
		}
		$status['state']     = 'error';
		$status['exit_code'] = $exitCode;
		$status['message']   = substr($msg, 0, 500);
		$this->writeDocsStatus($status);
		return $status;
	}

	private function readDocsStatus(): array {
		$path = $this->docsStatusPath();
		if (!is_file($path)) {
			return ['state' => 'idle', 'counts' => null, 'message' => '',
			        'started_at' => null, 'finished_at' => null];
		}
		$data = json_decode((string) @file_get_contents($path), true);
		if (!is_array($data)) {
			return ['state' => 'idle', 'counts' => null, 'message' => '',
			        'started_at' => null, 'finished_at' => null];
		}
		return $data;
	}

	private function writeDocsStatus(array $status): void {
		@file_put_contents(
			$this->docsStatusPath(),
			json_encode($status, JSON_UNESCAPED_SLASHES | JSON_UNESCAPED_UNICODE),
			LOCK_EX
		);
	}

	/**
	 * Trigger an `occ files:scan` over the user's configured docs
	 * subtree. Best-effort: we ignore failures, the user can also do a
	 * manual refresh in the Files app to surface new files.
	 */
	private function scanDocsFolder(): void {
		$occ = \OC::$SERVERROOT . '/occ';
		if (!is_file($occ)) {
			return; // dev environment or unusual install layout
		}
		$path = '/' . $this->userId() . '/files/' . $this->getDocsFolder();
		// php is already running as www-data; no sudo needed.
		$cmd = ['php', $occ, 'files:scan', '--path=' . $path];
		$proc = @proc_open(
			$cmd,
			[1 => ['pipe', 'w'], 2 => ['pipe', 'w']],
			$pipes,
			\OC::$SERVERROOT
		);
		if (is_resource($proc)) {
			// Don't block on huge scans — give it 60s, then bail.
			$start = microtime(true);
			while (proc_get_status($proc)['running'] ?? false) {
				if (microtime(true) - $start > 60) {
					proc_terminate($proc, 9);
					break;
				}
				usleep(200 * 1000);
			}
			@fclose($pipes[1]);
			@fclose($pipes[2]);
			proc_close($proc);
		}
	}
}
