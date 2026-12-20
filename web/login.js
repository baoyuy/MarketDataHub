'use strict';

const form = document.querySelector('form');
const username = document.getElementById('username');
const password = document.getElementById('password');
const reveal = document.getElementById('reveal');
const submit = document.getElementById('submit');
const error = document.getElementById('error');
const initial = document.body.hasAttribute('data-initial');
const newPassword = document.getElementById('new-password');
const confirmation = document.getElementById('confirm-password');
const buttonText = submit.querySelector('span');
const action = initial ? '设置密码并登录' : '登录';

if (initial) {
  document.title = '首次登录 · MarketDataHub';
  document.querySelector('h1').textContent = '首次登录';
  document.querySelector('label[for="password"]').textContent = '首次登录码';
  password.placeholder = '本机领取的 32 位一次性码';
  password.autocomplete = 'one-time-code';
  reveal.hidden = true;
  const activation = document.getElementById('activation');
  activation.disabled = activation.hidden = false;
  buttonText.textContent = action;
} else {
  reveal.addEventListener('click', () => {
    password.type = password.type === 'password' ? 'text' : 'password';
    reveal.setAttribute('aria-pressed', String(password.type === 'text'));
  });
}

function invalid(field, message) {
  error.textContent = message;
  field.focus();
}

form.addEventListener('submit', async (event) => {
  event.preventDefault();
  if (submit.disabled) return;
  const data = { username: username.value, password: password.value };
  if (initial) {
    if (!/^[A-Za-z0-9_-]{32}$/.test(password.value)) return invalid(password, '请输入 32 位首次登录码。');
    const length = Array.from(newPassword.value).length;
    if (length < 12 || length > 128) return invalid(newPassword, '登录密码需要 12–128 个字符。');
    if (!newPassword.value.trim()) return invalid(newPassword, '登录密码不能全为空格。');
    if (newPassword.value.trim() === password.value) return invalid(newPassword, '登录密码不能与首次登录码相同。');
    if (newPassword.value !== confirmation.value) return invalid(confirmation, '两次输入的密码不一致。');
    data.newPassword = newPassword.value;
  }
  submit.disabled = true;
  buttonText.textContent = '登录中…';
  error.textContent = '';
  try {
    const response = await fetch('/login', {
      method: 'POST', mode: 'same-origin', credentials: 'same-origin', referrerPolicy: 'same-origin',
      redirect: 'error', signal: AbortSignal.timeout(15000), headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(data)
    });
    if (response.status === 200 && (await response.json()).ok === true) {
      password.value = newPassword.value = confirmation.value = '';
      location.replace('/');
      return;
    }
    if (response.status === 400) {
      error.textContent = initial ? '请检查新密码格式，或刷新页面后重试。' : '请刷新页面后重新登录。';
    } else if (response.status === 401) {
      error.textContent = initial ? '账号或首次登录码不正确，请重新输入。' : '账号或密码不正确，请重新输入。';
      password.value = '';
    } else if (response.status === 403) {
      error.textContent = '登录请求未通过验证，请刷新页面后重试。';
    } else if (response.status === 410 && initial) {
      error.textContent = '首次登录码已过期，请重新领取。';
      password.value = '';
    } else if (response.status === 429) {
      error.textContent = '登录尝试次数过多，请稍后再试。';
    } else {
      error.textContent = '登录服务暂不可用，请稍后重试。';
    }
  } catch {
    error.textContent = '暂时无法连接登录服务，请检查网络后重试。';
  }
  submit.disabled = false;
  buttonText.textContent = action;
  password.focus();
});
if (!document.body.hasAttribute('data-unconfigured')) {
  if (window.isSecureContext) submit.disabled = false;
  else error.textContent = '请使用 HTTPS 或本机地址访问后登录。';
}
