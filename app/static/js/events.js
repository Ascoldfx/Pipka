/* CSP-safe event delegation for static and dynamically rendered controls. */
document.addEventListener('click', event => {
  const target = event.target.closest('[data-action]');
  if (!target) return;

  const action = target.dataset.action;
  if (action === 'toggle-theme') (window.toggleTheme || (typeof toggleTheme !== 'undefined' ? toggleTheme : null))?.();
  else if (action === 'brand-home') {
    if (window.S && window.S.authenticated) {
      (window.switchTab || (typeof switchTab !== 'undefined' ? switchTab : null))?.('jobs');
    }
  }
  else if (action === 'trigger-scan') (window.triggerScan || (typeof triggerScan !== 'undefined' ? triggerScan : null))?.();
  else if (action === 'toggle-login') (window.toggleLogin || (typeof toggleLogin !== 'undefined' ? toggleLogin : null))?.();
  else if (action === 'dismiss-telegram-banner') {
    const banner = document.getElementById('tg-unlinked-banner');
    if (banner) banner.style.display = 'none';
  }
  else if (action === 'switch-tab') (window.switchTab || (typeof switchTab !== 'undefined' ? switchTab : null))?.(target.dataset.tab);
  else if (action === 'reset-filters') (window.resetJobFilters || (typeof resetJobFilters !== 'undefined' ? resetJobFilters : null))?.();
  else if (action === 'close-drawer') (window.closeInspectorDrawer || (typeof closeInspectorDrawer !== 'undefined' ? closeInspectorDrawer : null))?.();
  else if (action === 'drawer-prev-job') (window.stepInspectorJob || (typeof stepInspectorJob !== 'undefined' ? stepInspectorJob : null))?.(-1);
  else if (action === 'drawer-next-job') (window.stepInspectorJob || (typeof stepInspectorJob !== 'undefined' ? stepInspectorJob : null))?.(1);
  else if (action === 'drawer-deep-analyze') (window.runDeepAnalysis || (typeof runDeepAnalysis !== 'undefined' ? runDeepAnalysis : null))?.();
  else if (action === 'drawer-job-action') (window.drawerJobAction || (typeof drawerJobAction !== 'undefined' ? drawerJobAction : null))?.(target.dataset.jobAction, target);
  else if (action === 'toggle-country-drop') (window.toggleCountryDrop || (typeof toggleCountryDrop !== 'undefined' ? toggleCountryDrop : null))?.(event);
  else if (action === 'country-all') (window.msAll || (typeof msAll !== 'undefined' ? msAll : null))?.(event);
  else if (action === 'country-none') (window.msNone || (typeof msNone !== 'undefined' ? msNone : null))?.(event);
  else if (action === 'toggle-city-drop') (window.toggleCityDrop || (typeof toggleCityDrop !== 'undefined' ? toggleCityDrop : null))?.(event);
  else if (action === 'city-all') (window.msCityAll || (typeof msCityAll !== 'undefined' ? msCityAll : null))?.(event);
  else if (action === 'city-none') (window.msCityNone || (typeof msCityNone !== 'undefined' ? msCityNone : null))?.(event);
  else if (action === 'create-access-key') (window.createAccessKeyAccount || (typeof createAccessKeyAccount !== 'undefined' ? createAccessKeyAccount : null))?.(event);
  else if (action === 'login-access-key') (window.loginWithAccessKey || (typeof loginWithAccessKey !== 'undefined' ? loginWithAccessKey : null))?.(event);
  else if (action === 'open-key-login-modal') (window.openKeyLoginModal || (typeof openKeyLoginModal !== 'undefined' ? openKeyLoginModal : null))?.();
  else if (action === 'close-key-login-modal') (window.closeKeyLoginModal || (typeof closeKeyLoginModal !== 'undefined' ? closeKeyLoginModal : null))?.();
  else if (action === 'copy-fresh-key') (window.copyFreshAccessKey || (typeof copyFreshAccessKey !== 'undefined' ? copyFreshAccessKey : null))?.();
  else if (action === 'download-fresh-key') (window.downloadFreshAccessKey || (typeof downloadFreshAccessKey !== 'undefined' ? downloadFreshAccessKey : null))?.();
  else if (action === 'ack-fresh-key') (window.acknowledgeFreshAccessKey || (typeof acknowledgeFreshAccessKey !== 'undefined' ? acknowledgeFreshAccessKey : null))?.();
  else if (action === 'show-fresh-key-modal') (window.showFreshAccessKeyModal || (typeof showFreshAccessKeyModal !== 'undefined' ? showFreshAccessKeyModal : null))?.();
  else if (action === 'toggle-work-mode-drop') (window.toggleWMDrop || (typeof toggleWMDrop !== 'undefined' ? toggleWMDrop : null))?.(event);
  else if (action === 'set-work-mode') {
    (window.setWorkMode || (typeof setWorkMode !== 'undefined' ? setWorkMode : null))?.(target.dataset.mode);
    (window.closeWMDrop || (typeof closeWMDrop !== 'undefined' ? closeWMDrop : null))?.();
  }
  else if (action === 'set-ui-language') (window.setLang || (typeof setLang !== 'undefined' ? setLang : null))?.(target.dataset.lang);
  else if (action === 'save-profile') (window.saveProfile || (typeof saveProfile !== 'undefined' ? saveProfile : null))?.();
  else if (action === 'load-profile') (window.loadProfile || (typeof loadProfile !== 'undefined' ? loadProfile : null))?.();
  else if (action === 'set-ops-window') (window.setOpsWindow || (typeof setOpsWindow !== 'undefined' ? setOpsWindow : null))?.(Number(target.dataset.opsWindow));
  else if (action === 'refresh-ops') (window.loadOpsOverview || (typeof loadOpsOverview !== 'undefined' ? loadOpsOverview : null))?.(true);
  else if (action === 'close-modal') (window.closeModal || (typeof closeModal !== 'undefined' ? closeModal : null))?.();
  else if (action === 'set-language-level') {
    event.stopPropagation();
    (window._setLangLevel || (typeof _setLangLevel !== 'undefined' ? _setLangLevel : null))?.(target.dataset.languageCode, target.dataset.languageLevel);
  }
  else if (action === 'remove-language') {
    event.stopPropagation();
    (window._removeLang || (typeof _removeLang !== 'undefined' ? _removeLang : null))?.(target.dataset.languageCode);
  }
  else if (action === 'remove-excluded-keyword') {
    (window._removeExcludedKw || (typeof _removeExcludedKw !== 'undefined' ? _removeExcludedKw : null))?.(Number(target.dataset.keywordIndex));
  }
  else if (action === 'open-jobs') {
    const options = { tab: target.dataset.tab || 'jobs' };
    if (target.dataset.minScore !== undefined) options.minScore = Number(target.dataset.minScore);
    if (target.dataset.source !== undefined) options.source = target.dataset.source;
    if (window.openJobsView) window.openJobsView(options);
  }
  else if (action === 'ops-card') if (window.handleOpsCardAction) window.handleOpsCardAction(target.dataset.opsAction);
  else if (action === 'open-feedback') (window.openFeedbackModal || (typeof openFeedbackModal !== 'undefined' ? openFeedbackModal : null))?.();
  else if (action === 'close-feedback') (window.closeFeedbackModal || (typeof closeFeedbackModal !== 'undefined' ? closeFeedbackModal : null))?.();
  else if (action === 'submit-feedback') (window.submitFeedback || (typeof submitFeedback !== 'undefined' ? submitFeedback : null))?.();
  else if (action === 'complete-onboarding') (window.completeOnboarding || (typeof completeOnboarding !== 'undefined' ? completeOnboarding : null))?.();
  else if (action === 'open-smart-setup') (window.switchTab || (typeof switchTab !== 'undefined' ? switchTab : null))?.('settings');
  else if (action === 'refresh-jobs-now') {
    (window.loadStats || (typeof loadStats !== 'undefined' ? loadStats : null))?.();
    (window.loadJobs || (typeof loadJobs !== 'undefined' ? loadJobs : null))?.();
  }
  else if (action === 'start-checkout') (window.startCheckout || (typeof startCheckout !== 'undefined' ? startCheckout : null))?.(target.dataset.tier);
  else if (action === 'test-fulfill') (window.testFulfill || (typeof testFulfill !== 'undefined' ? testFulfill : null))?.(target.dataset.txId);
  else if (action === 'redeem-token') (window.redeemPromoToken || (typeof redeemPromoToken !== 'undefined' ? redeemPromoToken : null))?.();
  else if (action === 'create-promo-token') (window.createPromoTokenAdmin || (typeof createPromoTokenAdmin !== 'undefined' ? createPromoTokenAdmin : null))?.();
  else if (action === 'copy-promo-token') (window.copyPromoTokenAdmin || (typeof copyPromoTokenAdmin !== 'undefined' ? copyPromoTokenAdmin : null))?.(target.dataset.tokenCode);
  else if (action === 'revoke-promo-token') {
    const tokenId = Number(target.dataset.tokenId);
    if (Number.isSafeInteger(tokenId) && tokenId > 0 && window.revokePromoTokenAdmin) window.revokePromoTokenAdmin(tokenId);
  }
  else if (action === 'prefill-token-user') {
    const userId = Number(target.dataset.userId);
    if (window.prefillTokenForUser) window.prefillTokenForUser(userId, target.dataset.userEmail || '', target.dataset.userName || '');
  }
  else if (action === 'view-admin-user') {
    const userId = Number(target.dataset.userId);
    if (Number.isSafeInteger(userId) && userId > 0 && window.viewAdminUserProfile) window.viewAdminUserProfile(userId);
  }
  else if (action === 'delete-user') {
    const userId = Number(target.dataset.userId);
    if (Number.isSafeInteger(userId) && userId > 0 && window.deleteUser) window.deleteUser(userId, target.dataset.userName || '');
  }
});

document.addEventListener('change', event => {
  if (event.target.matches('[data-change-action="country-toggle"]')) onCountryToggle();
  else if (event.target.matches('[data-change-action="city-toggle"]')) onCityToggle();
  else if (event.target.id === 'guest-lang-dropdown' || event.target.matches('[data-change-action="switch-guest-lang"]')) {
    if (typeof window.switchGuestLanguage === 'function') {
      window.switchGuestLanguage(event.target.value, true);
    }
  }
  else if (event.target.id === 'pt-type') {
    const creditsInput = document.getElementById('pt-credits');
    if (creditsInput) {
      creditsInput.value = event.target.value === 'vip' ? '0' : '100';
    }
  }
});
