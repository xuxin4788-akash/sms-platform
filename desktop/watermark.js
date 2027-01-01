const identity = new URLSearchParams(location.search).get('name')
const clock = new Intl.DateTimeFormat('es-VE', {timeZone:'America/Caracas', dateStyle:'short', timeStyle:'short'})
function draw() {
  const stamp = identity + '\n' + clock.format() + ' VE'
  const count = Math.ceil(innerWidth/290) * Math.ceil(innerHeight/165)
  document.body.replaceChildren(...Array.from({length:count}, () => {
    const tile = document.createElement('span')
    tile.textContent = stamp
    return tile
  }))
}
draw()
window.addEventListener('resize',draw)
setInterval(draw,60000)
