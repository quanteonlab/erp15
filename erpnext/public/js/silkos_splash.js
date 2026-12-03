// Neutralize Frappe's hardcoded blue theme-color (#0089FF) so the desk
// splash / loading chrome stays white instead of tinted.
(function neutralizeSplashThemeColor() {
	const white = "#ffffff";
	for (const name of ["theme-color", "msapplication-navbutton-color"]) {
		const el = document.querySelector(`meta[name="${name}"]`);
		if (el) el.setAttribute("content", white);
	}
	const apple = document.querySelector('meta[name="apple-mobile-web-app-status-bar-style"]');
	if (apple) apple.setAttribute("content", "default");
})();
