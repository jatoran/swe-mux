export function localPreviewUrl(value:string):string|null{
  try{
    const url=new URL(value)
    if(url.protocol!=='http:'&&url.protocol!=='https:')return null
    const host=url.hostname.toLowerCase()
    // A wildcard bind is reported at its loopback address, so its link becomes that.
    // `localhost` is left as the name it is: it means either loopback family, and only
    // the daemon knows which one the server is bound on (Vite on Windows binds ::1).
    if(host==='0.0.0.0')url.hostname='127.0.0.1'
    else if(host==='[::]'||host==='::')url.hostname='[::1]'
    else if(host!=='localhost'&&host!=='127.0.0.1'&&host!=='[::1]'&&host!=='::1')return null
    // The query and fragment pick a view of the page (`?view=yoy`, `#/settings`), so
    // they travel with the link; the daemon keeps them in the page, never the origin.
    return url.toString()
  }catch{return null}
}
