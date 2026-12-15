/* Delegated handlers also cover forms inserted by HTMX. */
(function () {
  'use strict';
  function activate(section, selected) {
    section.querySelectorAll('[role="tab"]').forEach(function (tab) {
      const current = tab === selected;
      tab.setAttribute('aria-selected', String(current));
      tab.tabIndex = current ? 0 : -1;
      section.querySelector('#' + tab.getAttribute('aria-controls')).hidden = !current;
    });
  }

  document.addEventListener('click', function (event) {
    const tab = event.target.closest('[data-advanced-params] [role="tab"]');
    if (tab) activate(tab.closest('[data-advanced-params]'), tab);
  });

  document.addEventListener('keydown', function (event) {
    const tab = event.target.closest('[data-advanced-params] [role="tab"]');
    if (!tab) return;
    const section = tab.closest('[data-advanced-params]');
    const tabs = Array.from(section.querySelectorAll('[role="tab"]'));
    const i = tabs.indexOf(tab);
    const next = { ArrowRight: i + 1, ArrowLeft: i - 1, Home: 0, End: tabs.length - 1 }[event.key];
    if (typeof next !== 'number') return;
    event.preventDefault();
    const selected = tabs[(next + tabs.length) % tabs.length];
    activate(section, selected);
    selected.focus();
  });

  // One submit can emit several invalid events. Keep the first field visible.
  const revealing = new WeakSet();
  document.addEventListener('invalid', function (event) {
    const field = event.target;
    const section = field.closest('[data-advanced-params]');
    if (!section || revealing.has(section)) return;
    section.open = true;
    const panel = field.closest('[role="tabpanel"]');
    if (!panel) return;
    revealing.add(section);
    queueMicrotask(function () { revealing.delete(section); });
    activate(section, section.querySelector('#' + panel.getAttribute('aria-labelledby')));
  }, true);
})();
