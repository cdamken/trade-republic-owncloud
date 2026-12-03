<?php
/**
 * Renders the HTML pages (portfolio + analytics).
 *
 * No data is inlined — both pages fetch JSON via the api#data route, which
 * is what isolates one user from another at request time.
 */

namespace OCA\TradeRepublic\Controller;

use OCP\AppFramework\Controller;
use OCP\AppFramework\Http;
use OCP\AppFramework\Http\ContentSecurityPolicy;
use OCP\AppFramework\Http\RedirectResponse;
use OCP\AppFramework\Http\TemplateResponse;
use OCP\App\IAppManager;
use OCP\IRequest;
use OCP\IURLGenerator;
use OCP\IUserSession;

class PageController extends Controller {

	private $urlGenerator;
	private $userSession;
	private $appManager;

	public function __construct(
		string $appName,
		IRequest $request,
		IURLGenerator $urlGenerator,
		IUserSession $userSession,
		IAppManager $appManager
	) {
		parent::__construct($appName, $request);
		$this->urlGenerator = $urlGenerator;
		$this->userSession = $userSession;
		$this->appManager = $appManager;
	}

	/**
	 * Cross-link to the companion "TR Trading" write app (tr_trade), but only
	 * when it is actually installed and enabled for this user. Returns null
	 * otherwise so the top-bar renders no dead link. linkToRoute is safe here
	 * because an enabled app always has its routes loaded.
	 */
	private function trTradeLink(): ?string {
		$user = $this->userSession->getUser();
		if ($user === null || !$this->appManager->isEnabledForUser('tr_trade', $user)) {
			return null;
		}
		try {
			return $this->urlGenerator->linkToRoute('tr_trade.page.index');
		} catch (\Throwable $e) {
			return null;
		}
	}

	/**
	 * @NoAdminRequired
	 * @NoCSRFRequired
	 */
	public function index() {
		return $this->renderTemplate('main');
	}

	/**
	 * @NoAdminRequired
	 * @NoCSRFRequired
	 */
	public function analytics() {
		return $this->renderTemplate('analytics');
	}

	/**
	 * @NoAdminRequired
	 * @NoCSRFRequired
	 */
	public function settings() {
		return $this->renderTemplate('settings');
	}

	/**
	 * @NoAdminRequired
	 * @NoCSRFRequired
	 */
	public function glossary() {
		return $this->renderTemplate('glossary');
	}

	/**
	 * @NoAdminRequired
	 * @NoCSRFRequired
	 */
	public function dividends() {
		return $this->renderTemplate('dividends');
	}

	/**
	 * @NoAdminRequired
	 * @NoCSRFRequired
	 */
	public function orders() {
		return $this->renderTemplate('orders');
	}

	/**
	 * @NoAdminRequired
	 * @NoCSRFRequired
	 */
	public function ledger() {
		return $this->renderTemplate('ledger');
	}

	/**
	 * @NoAdminRequired
	 * @NoCSRFRequired
	 */
	public function savings() {
		return $this->renderTemplate('savings');
	}

	/**
	 * Render the page, or redirect to ownCloud login if the visitor is not
	 * authenticated. Without this guard ownCloud sometimes returns a bare
	 * 403 "Access forbidden" page instead of a friendly redirect to login.
	 */
	private function renderTemplate(string $template): \OCP\AppFramework\Http\RedirectResponse|\OCP\AppFramework\Http\TemplateResponse {
		if (!$this->userSession->isLoggedIn()) {
			$here = $this->urlGenerator->linkToRoute(
				'trade_republic.page.' . ($template === 'analytics' ? 'analytics' : 'index')
			);
			$login = $this->urlGenerator->linkToRoute('core.login.showLoginForm')
			       . '?redirect_url=' . rawurlencode($here);
			return new RedirectResponse($login);
		}
		\OCP\Util::addStyle($this->appName, 'dashboard');
		// Analytics page needs Chart.js. Loaded BEFORE the page script so
		// `new Chart(...)` is available when analytics.js runs.
		// NOTE: ownCloud's JSResourceLocator auto-appends ".js"; pass the
		// path WITHOUT the suffix or it becomes "...js.js" → 404.
		if ($template === 'analytics' || $template === 'dividends') {
			\OCP\Util::addScript($this->appName, 'vendor/chart.umd.min');
		}
		$scriptMap = [
			'main'      => 'dashboard',
			'analytics' => 'analytics',
			'settings'  => 'settings',
			'glossary'  => 'glossary',
			'dividends' => 'dividends',
			'orders'    => 'orders',
			'ledger'    => 'ledger',
			'savings'   => 'savings',
		];
		// _shared.js holds fmtEUR / fmtEUR0 / fmtSignedEUR / fmtPct /
		// fmtDate / monthKey / monthLabel / parseCsv. Originally loaded
		// only on orders + ledger (the pages it was first written for);
		// v0.1.40 loads it on EVERY template so every page can use the
		// same formatters. Per-page JS files used to declare local
		// `const fmtE` / `const fmtP` inside loadCockpit() bodies — all
		// removed in v0.1.40 in favor of the globals here.
		//
		// Mirror of Trade-Republic-Dashboard's _shared.js pattern
		// (commit 66cc26d).
		\OCP\Util::addScript($this->appName, '_shared');
		// Shared "🔄 Update Now" flow — loaded BEFORE the per-page script so the
		// in-place update button works on every page (Analytics/Dividends/
		// Settings/Glossary previously had a static link that bounced the user
		// to Portfolio). Main (Portfolio) opts out via data-update-flow-owner
		// because dashboard.js still owns the button there (verbatim port).
		\OCP\Util::addScript($this->appName, 'update_flow');
		\OCP\Util::addScript($this->appName, $scriptMap[$template] ?? 'dashboard');

		$params = [
			'routes' => [
				'index'        => $this->urlGenerator->linkToRoute('trade_republic.page.index'),
				'analytics'    => $this->urlGenerator->linkToRoute('trade_republic.page.analytics'),
				'settings'     => $this->urlGenerator->linkToRoute('trade_republic.page.settings'),
				'glossary'     => $this->urlGenerator->linkToRoute('trade_republic.page.glossary'),
				'dividends'    => $this->urlGenerator->linkToRoute('trade_republic.page.dividends'),
				'orders'       => $this->urlGenerator->linkToRoute('trade_republic.page.orders'),
				'ledger'       => $this->urlGenerator->linkToRoute('trade_republic.page.ledger'),
				'savings'      => $this->urlGenerator->linkToRoute('trade_republic.page.savings'),
				'data'         => $this->urlGenerator->linkToRoute('trade_republic.api.data', ['type' => '__TYPE__']),
				'analysisData' => $this->urlGenerator->linkToRoute('trade_republic.api.analysisData'),
				'config'       => $this->urlGenerator->linkToRoute('trade_republic.api.getConfig'),
				'update'       => $this->urlGenerator->linkToRoute('trade_republic.api.update'),
				'reset'        => $this->urlGenerator->linkToRoute('trade_republic.api.reset'),
				'downloadDocs' => $this->urlGenerator->linkToRoute('trade_republic.api.downloadDocs'),
				'docsStatus'   => $this->urlGenerator->linkToRoute('trade_republic.api.docsStatus'),
				'docsFolder'   => $this->urlGenerator->linkToRoute('trade_republic.api.getDocsFolder'),
				'exportCsv'    => $this->urlGenerator->linkToRoute('trade_republic.api.exportCsv', ['kind' => '__KIND__']),
			],
			// Return link to the companion write app "TR Trading" (tr_trade).
			// null when that app is not enabled — the top-bar then shows no link.
			'trTradeLink' => $this->trTradeLink(),
		];

		$response = new TemplateResponse($this->appName, $template, $params);
		$csp = new ContentSecurityPolicy();
		// Verbatim upstream HTML/JS has many inline `style="..."` attributes
		// and Chart.js draws canvases dynamically — both require relaxed
		// style-src. Inline <script> remains blocked; inline event handlers
		// were re-wired to addEventListener.
		$csp->allowInlineStyle(true);
		$response->setContentSecurityPolicy($csp);
		return $response;
	}
}
