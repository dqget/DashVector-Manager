const header = document.querySelector('[data-header]');
const menuButton = document.querySelector('.nav-toggle');
const mobileMenu = document.querySelector('#mobile-menu');
const reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches;

function updateHeader() {
  header.classList.toggle('scrolled', window.scrollY > 24);
}

function closeMenu() {
  menuButton.setAttribute('aria-expanded', 'false');
  menuButton.setAttribute('aria-label', '打开导航菜单');
  mobileMenu.hidden = true;
  document.body.classList.remove('menu-open');
}

menuButton.addEventListener('click', () => {
  const isOpen = menuButton.getAttribute('aria-expanded') === 'true';
  menuButton.setAttribute('aria-expanded', String(!isOpen));
  menuButton.setAttribute('aria-label', isOpen ? '打开导航菜单' : '关闭导航菜单');
  mobileMenu.hidden = isOpen;
  document.body.classList.toggle('menu-open', !isOpen);
});

mobileMenu.querySelectorAll('a').forEach((link) => link.addEventListener('click', closeMenu));

document.addEventListener('keydown', (event) => {
  if (event.key === 'Escape' && menuButton.getAttribute('aria-expanded') === 'true') {
    closeMenu();
    menuButton.focus();
  }
});

window.addEventListener('resize', () => {
  if (window.innerWidth > 860) closeMenu();
});
window.addEventListener('scroll', updateHeader, { passive: true });
updateHeader();

const revealItems = document.querySelectorAll('.reveal');
if (reducedMotion || !('IntersectionObserver' in window)) {
  revealItems.forEach((item) => item.classList.add('visible'));
} else {
  const revealObserver = new IntersectionObserver((entries, observer) => {
    entries.forEach((entry) => {
      if (entry.isIntersecting) {
        entry.target.classList.add('visible');
        observer.unobserve(entry.target);
      }
    });
  }, { threshold: 0.12, rootMargin: '0px 0px -40px' });
  revealItems.forEach((item) => revealObserver.observe(item));
}

const workflowContent = {
  connect: { title: '连接 DashVector 集群', index: '1 / 3' },
  import: { title: '批量导入与数据校验', index: '2 / 3' },
  explore: { title: '检索、探索与交付', index: '3 / 3' }
};

const workflowSteps = document.querySelectorAll('.workflow-step');
const workflowPanels = document.querySelectorAll('.workflow-panel');
const workflowTitle = document.querySelector('#workflow-title');
const workflowCounter = document.querySelector('.display-bar > small');

workflowSteps.forEach((step) => {
  step.addEventListener('click', () => {
    const selectedStep = step.dataset.step;
    workflowSteps.forEach((item) => {
      const isSelected = item === step;
      item.classList.toggle('active', isSelected);
      item.setAttribute('aria-pressed', String(isSelected));
    });
    workflowPanels.forEach((panel) => {
      const isSelected = panel.dataset.panel === selectedStep;
      panel.hidden = !isSelected;
      panel.classList.toggle('active', isSelected);
    });
    workflowTitle.textContent = workflowContent[selectedStep].title;
    workflowCounter.textContent = workflowContent[selectedStep].index;
  });
});

document.querySelector('#current-year').textContent = new Date().getFullYear();
