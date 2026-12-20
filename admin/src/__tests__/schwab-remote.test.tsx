import type { ReactElement } from 'react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { SchwabAuthPanel } from '../components/provider/SchwabOAuthSection';

const state = vi.hoisted(() => ({
  routes: {} as Record<string, unknown>,
  calls: [] as { url: string; method: string; body?: Record<string, unknown> }[],
}));

vi.mock('../lib/api', () => ({
  getErrorMessage: (error: unknown) => (error instanceof Error ? error.message : String(error)),
  fetcher: (url: string, options: RequestInit = {}) => {
    const method = options.method ?? 'GET';
    state.calls.push({ url, method, body: options.body ? JSON.parse(String(options.body)) : undefined });
    const value = state.routes[`${method} ${url}`] ?? state.routes[url];
    return value === undefined ? Promise.reject(new Error(`unmocked ${method} ${url}`)) : Promise.resolve(value);
  },
}));

function renderPanel(ui: ReactElement) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>{ui}</MemoryRouter>
    </QueryClientProvider>,
  );
}

const credentials = ['api_key', 'app_secret', 'token_json', 'alert_webhook_url', 'token_service_api_key'].map(
  (credential_name) => ({ provider: 'schwab', credential_name, set: false, updated_at: null }),
);

function configure(connection: Record<string, unknown>, status: Record<string, unknown>) {
  state.routes = {
    '/api/admin/credentials': credentials,
    '/api/admin/schwab/config': {
      connection_config: {
        callback_url: 'https://127.0.0.1:8182',
        manual_token_mode: false,
        force_refresh_token: true,
        rate_limit_per_min: 0,
        rate_limit_max_wait_seconds: 2,
        ...connection,
      },
    },
    '/api/admin/schwab/auth/status': status,
    'PUT /api/admin/schwab/config': {},
  };
}

describe('Schwab token source', () => {
  beforeEach(() => {
    state.calls = [];
  });

  it('local mode shows app credentials and the OAuth button', async () => {
    configure({ token_source: 'local' }, { status: 'active', paused: false, token_source: 'local' });
    renderPanel(<SchwabAuthPanel />);
    expect(await screen.findByRole('button', { name: /re-authorize/i })).toBeTruthy();
    expect(screen.getAllByLabelText(/app_secret/i).length).toBeGreaterThan(0);
    expect(screen.queryAllByLabelText(/token_service_api_key/i)).toHaveLength(0);
    expect(screen.queryByLabelText(/token service url/i)).toBeNull();
  });

  it('remote mode shows the service key, URL and status and hides the OAuth buttons', async () => {
    configure(
      { token_source: 'remote', token_service_url: 'https://tokens.example.test' },
      {
        status: 'active',
        paused: false,
        token_source: 'remote',
        days_remaining: 3,
        expires_at: '2026-12-24T10:00:00Z',
        access_token_expires_at: '2026-12-21T10:30:00Z',
        last_refresh_at: '2026-12-21T10:00:00Z',
      },
    );
    renderPanel(<SchwabAuthPanel />);
    expect(((await screen.findByLabelText(/token service url/i)) as HTMLInputElement).value).toBe('https://tokens.example.test');
    expect(screen.getAllByLabelText(/token_service_api_key/i).length).toBeGreaterThan(0);
    expect(screen.queryAllByLabelText(/app_secret/i)).toHaveLength(0);
    expect(screen.getByText(/\(3 days\)/)).toBeTruthy();
    expect(screen.getByText(/last refresh/i)).toBeTruthy();
    expect(screen.queryByRole('button', { name: /authorize/i })).toBeNull();
    expect(screen.queryByLabelText(/redirect uri/i)).toBeNull();
  });

  it('remote mode with a required re-login points to the token service', async () => {
    configure({ token_source: 'remote' }, { status: 'expired', paused: true, token_source: 'remote', days_remaining: 0 });
    renderPanel(<SchwabAuthPanel />);
    expect(await screen.findByText(/log in at the token service/i)).toBeTruthy();
  });

  it('saves the token source and URL', async () => {
    configure({ token_source: 'local' }, { status: 'active', paused: false, token_source: 'local' });
    const user = userEvent.setup();
    renderPanel(<SchwabAuthPanel />);
    await user.click(await screen.findByLabelText(/token source/i));
    await user.click(await screen.findByRole('option', { name: /remote/i }));
    await user.type(await screen.findByLabelText(/token service url/i), 'https://tokens.example.test');
    await user.click(screen.getByRole('button', { name: /save configuration/i }));
    await waitFor(() => {
      const put = state.calls.find((c) => c.method === 'PUT' && c.url === '/api/admin/schwab/config');
      expect(put?.body).toMatchObject({ token_source: 'remote', token_service_url: 'https://tokens.example.test' });
    });
  });

  it('credential fields follow the selected, unsaved token source', async () => {
    configure({ token_source: 'local' }, { status: 'active', paused: false, token_source: 'local' });
    const user = userEvent.setup();
    renderPanel(<SchwabAuthPanel />);
    expect((await screen.findAllByLabelText(/app_secret/i)).length).toBeGreaterThan(0);
    await user.click(await screen.findByLabelText(/token source/i));
    await user.click(await screen.findByRole('option', { name: /remote/i }));
    await waitFor(() => {
      expect(screen.getAllByLabelText(/token_service_api_key/i).length).toBeGreaterThan(0);
    });
    expect(screen.queryAllByLabelText(/app_secret/i)).toHaveLength(0);
  });

  it('does not send an unchanged token service URL', async () => {
    configure(
      { token_source: 'remote', token_service_url: 'https://from-environment.example.test' },
      { status: 'active', paused: false, token_source: 'remote' },
    );
    const user = userEvent.setup();
    renderPanel(<SchwabAuthPanel />);
    await screen.findByLabelText(/token service url/i);
    await user.click(screen.getByRole('button', { name: /save configuration/i }));
    await waitFor(() => {
      expect(state.calls.some((c) => c.method === 'PUT' && c.url === '/api/admin/schwab/config')).toBe(true);
    });
    const put = state.calls.find((c) => c.method === 'PUT' && c.url === '/api/admin/schwab/config');
    expect(put?.body).not.toHaveProperty('token_service_url');
    expect(put?.body).not.toHaveProperty('token_source');
  });

  it('tells a rejected API key apart from an unreachable service', async () => {
    configure({ token_source: 'remote' }, { status: 'invalid_key', paused: false, token_source: 'remote' });
    renderPanel(<SchwabAuthPanel />);
    expect(await screen.findByText(/rejected the API key/i)).toBeTruthy();
    expect(screen.queryByText(/cannot be reached/i)).toBeNull();
  });

  it('names the effective app id and explains the client URL', async () => {
    configure(
      { token_source: 'remote', token_service_url: 'https://tokens.example.test/v1/schwab/apps/market-data' },
      { status: 'app_not_allowed', paused: false, token_source: 'remote', app_id: 'market-data' },
    );
    renderPanel(<SchwabAuthPanel />);
    expect(await screen.findByText(/not allowed to use the Schwab app 'market-data'/i)).toBeTruthy();
    expect(screen.getByText(/Schwab app: market-data/)).toBeTruthy();
    expect(screen.getByText(/Client URL from the token service/)).toBeTruthy();
  });
});
