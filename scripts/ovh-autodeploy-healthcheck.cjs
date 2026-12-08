const http = require('node:http');
const request = http.get({ host: '127.0.0.1', port: Number(process.env.PORT || 3000), path: '/', timeout: 5000 }, response => {
  response.resume();
  process.exit(response.statusCode === 200 ? 0 : 1);
});
request.on('timeout', () => request.destroy());
request.on('error', () => process.exit(1));
