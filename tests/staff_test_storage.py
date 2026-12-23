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
