import { addMirror } from '../src/mirror.js';

const button = document.getElementById('start');
const statusText = document.getElementById('status');
const errorText = document.getElementById('error');
const status = (message, waiting) => {
  statusText.textContent = message;
  if (waiting) button.textContent = waiting;
};

if (navigator.usb) {
  button.disabled = false;
} else {
  status('Open this page in Chrome or Edge on a computer, or Chrome on an Android phone with USB accessory support.');
}

button.addEventListener('click', async () => {
  button.disabled = true;
  button.textContent = 'Connecting…';
  errorText.hidden = true;
  try {
    await addMirror(status);
  } catch (error) {
    status('Mirror setup stopped.');
    errorText.textContent = error.message;
    errorText.hidden = false;
  } finally {
    button.textContent = 'Add StarPilot mirror';
    button.disabled = false;
  }
});
