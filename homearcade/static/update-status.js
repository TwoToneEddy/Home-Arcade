setInterval(async () => {
  try {
    const response = await fetch(location.href, {cache: 'no-store'});
    if (response.ok) location.replace(response.url);
  } catch { /* The server is being replaced. Retry on the next tick. */ }
}, 8000);
