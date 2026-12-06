const pairingList = document.querySelector('#pair-requests');
async function refreshRequests() {
  try {
    if (document.visibilityState === 'visible') {
      const response = await fetch('/pair/requests', {cache: 'no-store'});
      if (response.ok) {
        const template = document.createElement('template');
        template.innerHTML = await response.text();
        for (const field of template.content.querySelectorAll('[name="page"]')) {
          field.value = location.pathname === '/settings' ? 'settings' : 'index';
        }
        if (pairingList.innerHTML !== template.innerHTML) pairingList.replaceChildren(template.content);
      }
    }
  } catch { /* Retry when the server is reachable again. */ }
  window.setTimeout(refreshRequests, 4000);
}
window.setTimeout(refreshRequests, 4000);
