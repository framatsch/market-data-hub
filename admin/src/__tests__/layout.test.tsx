import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import AdminLayout from '../layout/AdminLayout';
import { mockViewport } from '../test/matchMedia';

function renderLayout() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={client}><MemoryRouter initialEntries={['/admin']}><AdminLayout /></MemoryRouter></QueryClientProvider>);
}
const toggle = () => screen.getByLabelText('Toggle navigation');

beforeEach(() => {
  localStorage.clear();
  vi.stubGlobal('fetch', () => Promise.resolve(new Response('{}', { status: 200 })));
});
afterEach(() => vi.unstubAllGlobals());

describe('Navigation sidebar', () => {
  // 844 px: a phone in landscape uses the overlay too.
  it.each([390, 844])('closes the overlay after a menu item was chosen at %i px', async (width) => {
    mockViewport(width);
    renderLayout();
    expect(toggle().getAttribute('aria-expanded')).toBe('false');
    await userEvent.click(toggle());
    expect(toggle().getAttribute('aria-expanded')).toBe('true');
    // The overlay is a portal, so it comes after the hidden desktop sidebar.
    await userEvent.click(screen.getAllByText('Settings').at(-1)!);
    await waitFor(() => expect(toggle().getAttribute('aria-expanded')).toBe('false'));
  });

  it('collapses on a desktop and stays collapsed after a reload', async () => {
    mockViewport(1440);
    const first = renderLayout();
    expect(toggle().getAttribute('aria-expanded')).toBe('true');
    await userEvent.click(toggle());
    expect(toggle().getAttribute('aria-expanded')).toBe('false');
    first.unmount();
    renderLayout();
    expect(toggle().getAttribute('aria-expanded')).toBe('false');
  });
});
