(() => {
  'use strict';
  const toggle = document.getElementById('admin-menu-toggle');
  toggle?.addEventListener('click', () => {
    const open = toggle.getAttribute('aria-expanded') !== 'true';
    toggle.setAttribute('aria-expanded', String(open));
    toggle.closest('.admin-sidebar').classList.toggle('nav-open', open);
  });
})();
