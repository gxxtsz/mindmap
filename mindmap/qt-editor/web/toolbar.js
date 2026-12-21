/**
 * 在已创建的 Crepe 顶栏旁接入单行溢出菜单。每个文档网页只有一个编辑器，
 * 顶栏外壳与网页同寿命，内层按钮则会在切换只读时被 Crepe 销毁并重建。
 * 返回关闭菜单的函数，供宿主切换文档、编辑权或大纲位置时调用。
 *
 * @param {import('@milkdown/kit/prose/view').EditorView} view 当前文档的编辑视图
 * @returns {() => void} 关闭菜单，不主动移动宿主刚刚设置的焦点
 */
export function installToolbarOverflow(view) {
  const bar = view.dom.parentElement.querySelector('.milkdown-top-bar')
  const more = document.createElement('button')
  more.type = 'button'
  more.className = 'top-bar-more'
  more.title = '更多格式'
  more.setAttribute('aria-label', more.title)
  more.setAttribute('aria-haspopup', 'menu')
  more.setAttribute('aria-expanded', 'false')
  more.innerHTML = '<svg aria-hidden="true" viewBox="0 0 18 18">' +
    '<circle cx="3" cy="9" r="1.5"/><circle cx="9" cy="9" r="1.5"/><circle cx="15" cy="9" r="1.5"/></svg>'
  const menu = document.createElement('div')
  menu.id = 'top-bar-menu'
  menu.setAttribute('role', 'menu')
  menu.setAttribute('aria-label', more.title)
  more.setAttribute('aria-controls', menu.id)
  more.hidden = menu.hidden = true
  bar.append(more, menu)

  function close() {
    if (menu.hidden) return
    menu.hidden = true
    menu.replaceChildren()
    more.setAttribute('aria-expanded', 'false')
  }

  // 先让所有按钮参与不换行的布局，再一次性读取尺寸。分隔线归在右边的
  // 命令组内，收起整组时不留下孤立竖线。所有按钮刚好放得下时不预留省略号。
  function layout() {
    close()
    const row = bar.querySelector('.top-bar-inner')
    if (!row || !view.editable) {
      more.hidden = true
      return
    }
    const controls = Array.from(row.children)
    for (const control of controls) control.hidden = false
    more.hidden = false
    const available = row.clientWidth
    const widths = controls.map(control => control.offsetWidth)
    if (widths.reduce((sum, width) => sum + width, 0) <= available + more.offsetWidth) {
      more.hidden = true
      return
    }
    let used = 0
    let keep = 0
    for (const [i, control] of controls.entries()) {
      used += widths[i]
      if (used > available) break
      if (!control.classList.contains('top-bar-divider')) keep = i + 1
    }
    for (const control of controls.slice(keep)) control.hidden = true
  }

  // 每次打开都从顶栏的实时状态生成菜单，不搬动由 Crepe 管理的按钮。
  // 原按钮的 click 路径与键盘激活相同，会按当前选区再次检查禁用和只读状态。
  function open(keyboard, last = false) {
    if (!view.editable || more.hidden) return
    bar.querySelector('.top-bar-heading-button[aria-expanded="true"]')?.click()
    const fragment = document.createDocumentFragment()
    for (const command of bar.querySelectorAll('[data-top-bar-item][hidden]')) {
      const item = document.createElement('button')
      item.type = 'button'
      item.tabIndex = -1
      item.setAttribute('role', 'menuitem')
      item.disabled = command.disabled
      item.classList.toggle('active', command.classList.contains('active'))
      if (fragment.childElementCount && command.previousElementSibling?.matches('.top-bar-divider')) {
        fragment.append(document.createElement('hr'))
      }
      item.append(command.querySelector('svg').cloneNode(true), command.getAttribute('aria-label'))
      item.addEventListener('click', () => {
        close()
        if (!view.editable || command.disabled || !command.isConnected) return
        view.focus()
        command.click()
      })
      fragment.append(item)
    }
    menu.replaceChildren(fragment)
    menu.hidden = false
    menu.scrollTop = 0
    more.setAttribute('aria-expanded', 'true')
    if (keyboard) moveFocus(last ? 'End' : 'Home')
  }

  function moveFocus(key) {
    const items = Array.from(menu.querySelectorAll('button:enabled'))
    if (!items.length) return
    let index = items.indexOf(document.activeElement)
    if (key === 'Home') index = 0
    if (key === 'End') index = -1
    if (key === 'ArrowUp') index = index <= 0 ? -1 : index - 1
    if (key === 'ArrowDown') index = (index + 1) % items.length
    const next = items.at(index)
    next.focus({ preventScroll: true })
    next.scrollIntoView({ block: 'nearest' })
  }

  // 指针按下只保留编辑器选区。统一在 click 时执行，避免按下和抬起各执行一次。
  more.addEventListener('pointerdown', event => event.preventDefault())
  menu.addEventListener('pointerdown', event => {
    if (event.target.closest('button')) event.preventDefault()
  })
  more.addEventListener('click', event => menu.hidden ? open(event.detail === 0) : close())
  document.addEventListener('keydown', event => {
    if (menu.hidden) {
      if (event.target !== more || !['ArrowDown', 'ArrowUp'].includes(event.key)) return
      open(true, event.key === 'ArrowUp')
    } else if (event.key === 'Escape') {
      const returnFocus = menu.contains(document.activeElement)
      close()
      if (returnFocus) more.focus({ preventScroll: true })
    } else if (['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(event.key)) {
      moveFocus(event.key)
    } else {
      if (!menu.contains(event.target) && event.target !== more) close()
      return
    }
    event.preventDefault()
    event.stopPropagation()
  }, true)
  function dismissOutside(event) {
    if (!more.contains(event.target) && !menu.contains(event.target)) close()
  }
  document.addEventListener('pointerdown', dismissOutside)
  document.addEventListener('focusin', dismissOutside)
  window.addEventListener('blur', close)
  new ResizeObserver(layout).observe(bar)
  new MutationObserver(layout).observe(bar, { childList: true })
  layout()
  return close
}
