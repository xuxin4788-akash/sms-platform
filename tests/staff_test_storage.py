import io
import json
from PIL import Image


class Memory:
    def __init__(self):
        self.objects = {}

    def put(self,key,payload):
        self.objects[key] = payload

    def get(self,key):
        return self.objects[key]

    def delete(self,key):
        self.objects.pop(key,None)


def image(size=(24,32)):
    output = io.BytesIO()
    Image.new('RGB',size,'blue').save(output,format='JPEG',comment=b'sensitive_metadata')
    return output.getvalue()


def multipart(data):
    return dict(application=json.dumps(data),front=(io.BytesIO(image()),'secret.jpg'),
                portrait=(io.BytesIO(image()),'employee.jpg'),
                resume=(io.BytesIO(b'%PDF-1.4\n%%EOF'),'secret.pdf'))


def candidate():
    return dict(first_names='Alicia',last_names='Ríos',identity='V99112233',age=27,
                contact_phone='+584140001112',email='applicant@example.org',residence_state='Lara',
                power_backup=['Mini UPS'],avail_9_to_6=1,has_android=1,has_computer=0,has_stable_internet=1)


def snap():
    return {'photo':(io.BytesIO(image()),'camera.jpg')}


def apply_photos(client,url):
    proof = {}
    for field in ('front','portrait'):
        res = client.post(url+'/capture-token',json={'purpose':field})
        if res.status_code!=200:
            return {}
        ticket = res.json
        cid = ticket['capture_id']
        viewer = ticket['viewer_token']
        path = url+'/capture/'+cid+'/photo'
        headers = {'X-Capture-Token':viewer}
        if field == 'front':
            result = client.post(path,headers=headers,data=snap())
        else:
            result = client.post('/api/staff'+ticket['url'],data=snap())
        assert result.status_code == 200, result.json
        proof[field+'_capture_id'] = cid
        proof[field+'_viewer_token'] = viewer
    return proof


def registration(client,url,data,proof=None):
    payload = dict(data,**(apply_photos(client,url) if proof is None else proof))
    return dict(application=json.dumps(payload),resume=(io.BytesIO(b'%PDF-1.4\n%%EOF'),'secret.pdf'))


def employee_photos(client,fields=('front','portrait')):
    base='/api/staff-portal/payout-capture/'
    proof={}
    for field in fields:
        ticket=client.post(base+'token',json={'purpose':field})
        assert ticket.status_code==200, ticket.json
        cid=ticket.json['capture_id']
        result=client.post(base+cid+'/photo',data=snap())
        assert result.status_code==200, result.json
        proof[field+'_capture_id']=cid
    return proof
