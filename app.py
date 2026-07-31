import os
from flask import Flask, render_template, request, send_file
import yt_dlp

app = Flask(__name__)

# En Vercel, la única carpeta con permisos de escritura es /tmp
DOWNLOAD_FOLDER = '/tmp'

@app.route('/')
def home():
    return render_template('index.html')

@app.route('/descargar', methods=['POST'])
def descargar():
    url = request.form.get('url')
    if not url:
        return "No enviaste URL", 400
    
    try:
        # Configuración blindada
        ydl_opts = {
            'outtmpl': os.path.join(DOWNLOAD_FOLDER, '%(title)s.%(ext)s'),
            'format': 'best',
            'quiet': False, # Puesto en False para que veas en la terminal qué está pasando
            'socket_timeout': 60, # Aumentado a 60 segundos por si el internet está lento
            'retries': 10,        # Reintenta más veces antes de tirar error
        }
        
        # Forzamos a que use el node que ya tenés instalado
        # Si esto da error, el mensaje en la terminal nos dirá exactamente por qué
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            print(f"Descargando: {url}")
            info = ydl.extract_info(url, download=True)
            filename = ydl.prepare_filename(info)
            
        return send_file(filename, as_attachment=True)
        
    except Exception as e:
        error_msg = str(e)
        print(f"ERROR CRÍTICO: {error_msg}")
        return f"Error en el servidor: {error_msg}", 500

if __name__ == '__main__':
    app.run(debug=True)