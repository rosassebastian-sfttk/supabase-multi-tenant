export type Child = Node | string | null | undefined | false

/**
 * Small element builder. Text always goes through textContent / text nodes, never innerHTML,
 * so project names and API messages cannot inject markup.
 */
export function h<K extends keyof HTMLElementTagNameMap>(
  tag: K,
  attributes: Record<string, string> = {},
  ...children: Child[]
): HTMLElementTagNameMap[K] {
  const element = document.createElement(tag)
  for (const [name, value] of Object.entries(attributes)) {
    if (name === 'class') element.className = value
    else if (name === 'text') element.textContent = value
    else element.setAttribute(name, value)
  }
  for (const child of children) {
    if (child === null || child === undefined || child === false) continue
    element.append(child)
  }
  return element
}

export function button(
  label: string,
  onClick: () => void | Promise<void>,
  className = '',
  attributes: Record<string, string> = {},
): HTMLButtonElement {
  const element = h('button', { type: 'button', ...(className ? { class: className } : {}), ...attributes }, label)
  element.addEventListener('click', () => void onClick())
  return element
}
