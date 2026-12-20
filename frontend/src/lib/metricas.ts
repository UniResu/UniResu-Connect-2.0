/**
 * Eventos de uso enviados ao Umami Cloud (script em app/layout.tsx). Só o nome
 * do evento e, quando útil, uma opção de filtro: nunca o texto digitado, dados
 * da conta ou do projeto. Sem o script (bloqueador de anúncios, testes), não faz nada.
 */
type Umami = { track: (evento: string, dados?: Record<string, string>) => void };

export function registrarEvento(evento: string, dados?: Record<string, string>) {
  if (typeof window === "undefined") return;
  try {
    (window as unknown as { umami?: Umami }).umami?.track(evento, dados);
  } catch {
    // Métrica nunca interrompe a página.
  }
}
