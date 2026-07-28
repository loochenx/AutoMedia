'use strict';

const API = {
  csrfToken: null,

  async request(method, endpoint, body) {
    const headers = {};
    if (body !== undefined) headers['Content-Type'] = 'application/json';
    if (!['GET', 'HEAD', 'OPTIONS'].includes(method) && this.csrfToken) headers['X-CSRF-Token'] = this.csrfToken;
    const response = await fetch(endpoint, {
      method,
      credentials: 'same-origin',
      headers,
      body: body === undefined ? undefined : JSON.stringify(body)
    });
    if (response.status === 401 && !endpoint.startsWith('/api/v1/auth/')) {
      this.csrfToken = null;
      window.MediaVaultApp?.showLogin();
    }
    let payload = null;
    const type = response.headers.get('content-type') || '';
    if (type.includes('application/json')) payload = await response.json();
    else if (response.status !== 204) payload = await response.text();
    if (!response.ok) throw new Error(payload?.detail || payload?.message || `请求失败 (${response.status})`);
    return payload;
  },

  get(path) { return this.request('GET', path); },
  post(path, body = {}) { return this.request('POST', path, body); },
  put(path, body = {}) { return this.request('PUT', path, body); },
  delete(path) { return this.request('DELETE', path); },
  async session() { const data = await this.get('/api/v1/auth/session'); this.csrfToken = data.csrfToken || null; return data; },
  async login(password) { const data = await this.post('/api/v1/auth/login', {password}); this.csrfToken = data.csrfToken; return data; },
  async logout() { const data = await this.post('/api/v1/auth/logout'); this.csrfToken = null; return data; }
};
