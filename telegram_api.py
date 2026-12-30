import requests
MENU={'keyboard':[['🟠 BTC Alert','🟡 GOLD Alert']], 'resize_keyboard':True}
def call(token, method, data):
    r=requests.post(f'https://api.telegram.org/bot{token}/{method}',json=data,timeout=(5,12))
    r.raise_for_status()
    obj=r.json()
    if not obj.get('ok'): raise ValueError('Telegram API error')
    return obj['result']
def send(token,chat,msg,menu=False):
    try:
        data={'chat_id':chat,'text':msg}
        if menu: data['reply_markup']=MENU
        call(token,'sendMessage',data)
        return True
    except (requests.RequestException,ValueError,KeyError): return False
