class Objective(object):
    def __init__(self, parent):
        """
        parent: the UC2Client
        """
        self._parent = parent
        # Default parameters (adjust as needed)
        self.speed = 20000
        self.accel = 20000
        self.direction = -1
        self.endstoppolarity = 1
        self.timeout = 10
        # Default objective positions
        self.x0 = 1000
        self.x1 = 2000
        self.z0 = 0
        self.z1 = 0
        self.objectiveAxis = 0

        
    def home(self, direction=None, endstoppolarity=None, speed=None, hometimeout=20000, axis=None, isBlocking=False):
        """hometimeout in ms. Returns the Move of Motor.home()."""
        return self._parent.motor.home(
            self.objectiveAxis if axis is None else axis,
            speed=self.speed if speed is None else speed,
            direction=self.direction if direction is None else direction,
            polarity=self.endstoppolarity if endstoppolarity is None else endstoppolarity,
            timeout=hometimeout / 1000, wait=isBlocking)

    def setX0(self, x0):
        self.x0 = x0
        
    def setX1(self, x1):
        self.x1 = x1
        
    def setZ0(self, z0):
        self.z0 = z0
    
    def setZ1(self, z1):
        self.z1 = z1
        
    def getstatus(self):
        """
        Get the objective status.
        returns:  
        {"objective":{"x0":1000,"x1":2000,"z0":0, "z1":0, "pos":1000,"isHomed":1,"state":1,"isRunning":0}}
        """
        status = self._parent.get_json("/objective_get")["objective"]
        motor = self._parent.motor
        for key, axis in (("x0", 0), ("x1", 0), ("z0", 3), ("z1", 3)):
            status[key] = motor._units(axis, status[key])
        return status

    def calibrate(self, direction=None, endstoppolarity=None, isBlocking=False):
        """
        Calibrate the objective (sets the position=0 position).
        direction => homing direction (e.g. 1 or -1)
        endstoppolarity => polarity for endstop (e.g. 1 or -1)
        isBlocking => if True, waits for the MCU's response (home done); else returns immediately
        """
        if direction is None:
            direction = self.direction
        if endstoppolarity is None:
            endstoppolarity = self.endstoppolarity

        path = "/objective_act"
        payload = {
            "task": path,
            "calibrate": 1,
            "homeDirection": direction,
            "homeEndStopPolarity": endstoppolarity
        }

        r = self._parent.post_json(
            path, 
            payload, 
            getReturn=isBlocking, 
            timeout=self.timeout
        )
        return r

    def toggle(self, speed=None, accel=None, isBlocking=False):
        """
        Toggle between x0 and x1.
        speed, accel => override default speeds
        """
        if speed is None:
            speed = self.speed
        if accel is None:
            accel = self.accel

        path = "/objective_act"
        payload = {
            "task": path,
            "toggle": 1,
            "speed": abs(speed),
            "accel": abs(accel)
        }

        r = self._parent.post_json(
            path, 
            payload, 
            getReturn=isBlocking, 
            timeout=self.timeout
        )
        return r

    def move(self, slot=1, speed=None, accel=None, isBlocking=False):
        """
        Move to slot 1 (x0/z0) or slot 2 (x1/z1).
        slot => 1 or 2
        speed, accel => override default speeds
        """
        if speed is None:
            speed = self.speed
        if accel is None:
            accel = self.accel

        path = "/objective_act"
        payload = {
            "task": path,
            "move": slot,
            "speed": abs(speed),
            "accel": abs(accel),
            "obj": slot  # optional if you want to include it exactly as shown
        }

        r = self._parent.post_json(
            path, 
            payload, 
            getReturn=isBlocking, 
            timeout=self.timeout
        )
        return r

    def setPositions(self, x0=None, x1=None, z0=None, z1=None, isBlocking=False):
        """
        Set explicit positions in steps.
        If x0 == -1, the current position is used as x0.
        Example:
            {"task":"/objective_act", "x0": 1000, "x1": 2000}
            {"task":"/objective_act", "x0": -1, "x1": 2000}
            {"task":"/objective_act", "x0": 1000, "x1": -1, "z0": 1, "z1": 100}
        """
        if x0 is not None:
            self.x0 = x0
        if x1 is not None:
            self.x1 = x1
        if z0 is not None:
            self.z0 = z0
        if z1 is not None:
            self.z1 = z1

        path = "/objective_act"
        payload = {"task": path}

        # Only what was given. -1 tells the board to take the present position.
        for key, axis, value in (("x0", 0, x0), ("x1", 0, x1), ("z0", 3, z0), ("z1", 3, z1)):
            if value is not None:
                payload[key] = -1 if value == -1 else self._parent.motor._steps(axis, value)

        r = self._parent.post_json(
            path, 
            payload, 
            getReturn=isBlocking, 
            timeout=self.timeout
        )
        return r
