/* Local catalog. Translate application text only, never user-provided values. */
(() => {
  'use strict';
  let language = window.MARS_CONFIG?.language === 'en' ? 'en' : 'zh-CN';
  const catalog = window.MARS_CONFIG?.translations || {};
  function t(key, ...values) {
    const template = language === 'en' && Object.hasOwn(catalog, key) ? catalog[key] : key;
    return String(template).replace(/\{(\d+)\}/g, (token, index) => index < values.length ? String(values[index]) : token);
  }
  // Capture the original static nodes once. No MutationObserver or periodic DOM scan.
  const staticText = [], attributes = [];
  const walker = document.createTreeWalker(document.documentElement, NodeFilter.SHOW_TEXT);
  while (walker.nextNode()) {
    const node = walker.currentNode;
    if (node.parentElement?.closest('script, style')) continue;
    const value = node.nodeValue.trim();
    if (Object.hasOwn(catalog, value)) staticText.push([node, value, node.nodeValue]);
  }
  document.querySelectorAll('[title], [placeholder], [aria-label], [alt]').forEach(node => {
    for (const key of ['title','placeholder','aria-label','alt']) {
      const value = node.getAttribute(key);
      if (value && Object.hasOwn(catalog, value)) attributes.push([node, key, value]);
    }
  });
  function setLanguage(value) {
    language = value === 'en' ? 'en' : 'zh-CN';
    document.documentElement.lang = language;
    for (const [node,key,original] of staticText) {
      if (node.isConnected) node.nodeValue = original.replace(key, t(key));
    }
    for (const [node,key,value] of attributes) {
      if (node.isConnected) node.setAttribute(key,t(value));
    }
  }
  window.LayerDockI18n = { t, setLanguage, get language() {return language;} };
  setLanguage(language);
})();
